"""Private, credentials-free archive of decoded game-state response fields.

Archive each response separately. A missing or null field is not an empty
inventory, and a later delta is not a replacement for an earlier full list.
"""
from collections import Counter
import argparse
import datetime as dt
import hashlib
import hmac
import json
from pathlib import Path
import re
import secrets
import sys
import threading

try:
    import msgpack
except ModuleNotFoundError:
    # Project source checkout has the implementation vendored for offline use.
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'work/lib'))
    import msgpack
from save_tool_contract import LOGIN, ROUTES, UPDATE_FIELDS

ROOT_EQUIVALENT = {'user': 'user', 'user_room_items': 'user_room_items',
                   'presents': 'user_presents', 'user_gacha': 'user_gachas'}
SAFE_TOP = {
    '/tops/login.mpac': {'user', 'catalog_info', 'server_version', 'finished_reading_story_chapter_ids'},
    '/user_profiles/current.mpac': {'user_profile'},
    '/user_presents/list.mpac': {'presents', 'total_count', 'expired_present_num', 'max_display_count',
                                'max_receive_all_count'},
    '/user_presents/histories.mpac': {'presents'},
    '/rooms/storage.mpac': {'user_room_item', 'item_position'},
    '/rooms/all.mpac': {'user_characters', 'user_room_items', 'badge_count', 'today_liked_count'},
    '/rooms/all_storage.mpac': {'user_room_items'},
    '/room_shops/all.mpac': {'user_room_items'},
    '/patrols/top.mpac': {'user_patrol_modifies', 'user_patrols'},
    '/patrols/top_polling.mpac': {'user_patrol_modifies'},
    '/user_sticker_books/top.mpac': {'user_sticker_book'},
    '/user_sticker_books/storage.mpac': {'user_sticker_book'},
    '/user_sticker_books/all_storage.mpac': {'user_sticker_book'},
    '/gachas/list.mpac': {'user_gacha'},
    '/gachas/get_histories.mpac': {'gacha_histories'},
    '/panel_mission/progress.mpac': {'claimed_ids', 'disabled_ids', 'mission_progresses'},
    '/story_chronicles/top.mpac': {'claimed_ids', 'event_id', 'medal_item_id',
                                  'mission_progresses', 'story_chapter_group_mission_ids'},
    '/sticker_books/top.mpac': {'last_executed_gacha_id', 'parallel_event_id'},
}
AUTH_KEY = re.compile(r'(?i)(?:password|passwd|credential|authentication|authorization|cookie|oauth|'
                      r'api[_-]?key|session[_-]?id|client[_-]?id|device[_-]?id|android[_-]?id|'
                      r'(?:^|[_-])(?:id|access|refresh|auth|fcm|firebase|google)?[_-]?token(?:$|[_-]))')
IDENTITY_KEYS = {'user_id', 'account_id', 'client_id', 'encrypted_client_id', 'session_id', 'idfv', 'ad_id'}


def clean(value, path=(), removed=None):
    """Keep game data values/types; strip authentication and identity keys."""
    if removed is None:
        removed = Counter()
    if isinstance(value, dict):
        result = {}
        for key, item in value.items():
            if not isinstance(key, (str, int)) or isinstance(key, bool):
                raise ValueError('unsupported map key')
            normalized = re.sub(r'(?<=[a-z0-9])(?=[A-Z])', '_', key).lower() if isinstance(key, str) else ''
            if isinstance(key, str) and (AUTH_KEY.search(normalized) or normalized in IDENTITY_KEYS
                    or (normalized == 'id' and path and path[-1] == 'user')):
                removed['identity_or_auth'] += 1
                continue
            result[key] = clean(item, path + (key,), removed)
        return result
    if isinstance(value, list):
        return [clean(item, path, removed) for item in value]
    if isinstance(value, bytes):
        # Binary blobs have no verified schema and could contain credentials.
        raise ValueError('unclassified binary value')
    if value is None or isinstance(value, (str, int, bool, float)):
        return value
    raise ValueError('unsupported value')


def account_id(body):
    candidates = []
    update = body.get('updated_user_datas')
    for user in (body.get('user'), update.get('user') if isinstance(update, dict) else None):
        if isinstance(user, dict) and isinstance(user.get('id'), (int, str)):
            candidates.append(str(user['id']))
    if len(set(candidates)) > 1:
        raise ValueError('conflicting account identity')
    return candidates[0] if candidates else None


def response_fields(path, body, safe_top=SAFE_TOP):
    """Return only known state-model fields, preserving null vs absent."""
    if not isinstance(body, dict):
        raise ValueError('not a response map')
    update = body.get('updated_user_datas')
    safe = {}
    if isinstance(update, dict):
        safe['updated_user_datas'] = {key: value for key, value in update.items() if key in UPDATE_FIELDS}
    for key in safe_top.get(path, ()):
        if key in body:
            safe[key] = body[key]
    removed = Counter()
    screened = {}
    for key, value in safe.items():
        if key == 'updated_user_datas':
            screened[key] = {}
            for field, item in value.items():
                try:
                    screened[key][field] = clean(item, (field,), removed)
                except ValueError:
                    removed['unsupported_game_field'] += 1
        else:
            try:
                screened[key] = clean(value, (key,), removed)
            except ValueError:
                removed['unsupported_game_field'] += 1
    unknown = len(set(update) - UPDATE_FIELDS) if isinstance(update, dict) else 0
    return screened, removed, unknown


class Archive:
    """Single account per newly-created private capture directory."""
    def __init__(self, directory, safe_top=SAFE_TOP):
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=False)
        self.safe_top = safe_top
        self.key = secrets.token_bytes(32)
        self.identity = None
        self.lock = threading.Lock()
        self.number = 0
        self.root_counts = Counter()
        self.coverage = {field: {'responses': 0, 'null': 0, 'empty': 0, 'nonempty': 0}
                         for field in sorted(UPDATE_FIELDS)}
        self.closed = False

    def report(self):
        observed = {field for field, counts in self.coverage.items() if counts['responses']}
        observed.update(ROOT_EQUIVALENT[key] for key in self.root_counts if key in ROOT_EQUIVALENT)
        report = {'account_bound': self.identity is not None, 'responses': self.number,
                  'fields': self.coverage, 'root_counts': dict(self.root_counts),
                  'observed_count': len(observed), 'unobserved_fields': sorted(UPDATE_FIELDS-observed),
                  'capture_closed': self.closed}
        temporary = self.directory / 'coverage.tmp'
        temporary.write_text(json.dumps(report, indent=2), encoding='utf8')
        temporary.replace(self.directory / 'coverage.json')
        return report

    def capture(self, path, body, *, http_status=200, selectors=None):
        if path not in ROUTES or http_status != 200 or not isinstance(body, dict):
            return 'ignored'
        if type(body.get('app_status')) is not int or body.get('app_status') != 0:
            return 'non-success response'
        with self.lock:
            if self.closed:
                return 'closed'
            identity = account_id(body)
            if identity is not None:
                fingerprint = hmac.digest(self.key, identity.encode(), 'sha256')
                if self.identity is not None and not hmac.compare_digest(self.identity, fingerprint):
                    self.closed = True
                    self.report()
                    return 'account changed; capture closed'
                if self.identity is None and path == LOGIN:
                    self.identity = fingerprint
            if self.identity is None:
                return 'awaiting successful login'
            safe, removed, unknown = response_fields(path, body, self.safe_top)
            if not safe:
                return 'no allowlisted data'
            number = self.number + 1
            stem = self.directory / f'{number:04d}'
            payload = msgpack.packb(safe, use_bin_type=True)
            update = safe.get('updated_user_datas', {})
            stats = {}
            for key, value in update.items():
                if value is None:
                    kind, size = 'null', 0
                elif isinstance(value, (dict, list)):
                    kind, size = ('empty' if not value else 'nonempty'), len(value)
                else:
                    kind, size = 'nonempty', 1
                stats[key] = {'kind': kind, 'size': size}
            meta = {'time': dt.datetime.now(dt.timezone.utc).isoformat(), 'route': path,
                    'sha256': hashlib.sha256(payload).hexdigest(), 'bytes': len(payload),
                    'fields': stats, 'root_fields': sorted(safe), 'omissions': dict(removed),
                    'unknown_update_fields': unknown}
            if selectors:
                meta['selectors'] = selectors
            temp_payload = stem.with_suffix('.mpack.tmp')
            temp_meta = stem.with_suffix('.json.tmp')
            temp_payload.write_bytes(payload)
            temp_meta.write_text(json.dumps(meta, indent=2), encoding='utf8')
            temp_payload.replace(stem.with_suffix('.mpack'))
            temp_meta.replace(stem.with_suffix('.json'))
            self.number = number
            for key, item in stats.items():
                counts = self.coverage[key]
                counts['responses'] += 1
                counts[item['kind']] += 1
            self.root_counts.update(key for key in safe if key != 'updated_user_datas')
            self.report()
            return 'captured'

    def finish(self):
        with self.lock:
            self.closed = True
            return self.report()


def inspect(directory):
    """Verify every archived response without printing personal values."""
    directory = Path(directory)
    count = 0
    routes = Counter()
    for file in sorted(directory.glob('*.mpack')):
        raw = file.read_bytes()
        meta = json.loads(file.with_suffix('.json').read_text(encoding='utf8'))
        assert hashlib.sha256(raw).hexdigest() == meta['sha256'] and len(raw) == meta['bytes']
        obj = msgpack.unpackb(raw, raw=False, strict_map_key=False)
        assert clean(obj) == obj
        assert set(obj.get('updated_user_datas', {})) <= UPDATE_FIELDS
        routes[meta['route']] += 1
        count += 1
    coverage = json.loads((directory / 'coverage.json').read_text(encoding='utf8'))
    assert coverage['responses'] == count
    print('verified responses', count, 'routes', dict(routes))
    print('observed fields', sum(row['responses'] > 0 for row in coverage['fields'].values()),
          'of', len(UPDATE_FIELDS))
    for field, stats in coverage['fields'].items():
        if stats['responses']:
            print(field, stats)
    return coverage


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('directory', type=Path)
    inspect(parser.parse_args().directory)
