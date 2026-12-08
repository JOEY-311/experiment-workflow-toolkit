"""Monitor-only experiment profiles; never writes to experiment directories."""
import hashlib
import json
from pathlib import Path


def within(path, root):
    path = Path(path).resolve()
    path.relative_to(Path(root).resolve())
    return path


def load_profiles(config, allowed_root):
    data = json.loads(Path(config).read_text())
    return validate_profiles(data, allowed_root)


def validate_profiles(data, allowed_root):
    profiles = data['experiments']
    if not isinstance(profiles, list) or len(profiles) > 20:
        raise ValueError('最多可配置 20 个实验')
    seen = set()
    result = []
    for item in profiles:
        item = dict(item)
        key = item['id']
        if not isinstance(key, str) or not key or key in seen:
            raise ValueError('实验 id 必须是非空且唯一的字符串')
        seen.add(key)
        if not Path(item['run_dir']).is_absolute():
            raise ValueError('实验目录必须使用绝对路径')
        item['run_dir'] = str(within(item['run_dir'], allowed_root))
        if item.get('adapter') not in ('phase3', 'json'):
            raise ValueError('adapter 需要是 phase3 或 json')
        item['name'] = str(item.get('name', key))
        item['unit'] = str(item.get('unit', 'episode' if item['adapter'] == 'phase3' else 'step'))
        if item['adapter'] == 'json':
            fields = item.get('fields', {})
            if not fields:
                raise ValueError('JSON 适配器需要配置 fields')
            for name, field in fields.items():
                if name not in ('complete', 'planned', 'state', 'updated_utc'):
                    raise ValueError('不支持的进度字段：'+name)
                if Path(field['file']).is_absolute() or not isinstance(field['key'], str):
                    raise ValueError('字段需要相对文件路径和点分隔 JSON 键名')
                within(Path(item['run_dir'])/field['file'], item['run_dir'])
        # Progress histories from a changed directory/mapping must never be mixed.
        item['revision'] = hashlib.sha256(json.dumps(item, sort_keys=True).encode()).hexdigest()[:16]
        result.append(item)
    return result


def read_profile(spec, phase3_reader):
    run = Path(spec['run_dir'])
    if spec['adapter'] == 'phase3':
        # An unrelated manifest must not look like an experiment at 0% completion.
        if not (run/'manifest.json').is_file():
            value = {'state': 'not_found', 'complete': None, 'planned': None}
        else:
            manifest = json.loads((run/'manifest.json').read_text())
            if not isinstance(manifest.get('jobs'), list) or not manifest.get('new_episodes'):
                raise ValueError('该目录不符合 Phase3 格式，请配置匹配的读取规则')
            value = phase3_reader(run)
        value['adapter_label'] = 'Phase3'
    else:
        value = {'state': 'unknown', 'complete': None, 'planned': None,
                 'supervisor_alive': None, 'adapter_label': 'JSON 字段映射'}
        files = {}
        for name, field in spec['fields'].items():
            path = within(run/field['file'], run)
            if path not in files:
                files[path] = json.loads(path.read_text())
            found = files[path]
            for key in field['key'].split('.'):
                if not isinstance(found, dict) or key not in found:
                    raise ValueError('找不到字段 '+field['file']+':'+field['key'])
                found = found[key]
            if name in ('complete', 'planned'):
                if isinstance(found, bool) or not isinstance(found, (float, int)) or not 0 <= found < float('inf'):
                    raise ValueError('进度必须是非负有限数值：'+name)
            elif name == 'state':
                found = str(spec.get('state_map', {}).get(str(found), str(found)))
            elif found is not None:
                found = str(found)
            value[name if name != 'updated_utc' else 'state_updated_utc'] = found
        if value['planned'] is not None and value['planned'] <= 0:
            raise ValueError('总进度需要大于 0')
    value.update(profile_id=spec['id'], profile_revision=spec['revision'],
                 run_dir=str(run), run_name=spec['name'], unit=spec['unit'])
    return value
