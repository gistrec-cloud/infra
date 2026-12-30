"""Validate the move and build a play-local registry without touching live apps."""

from pathlib import PurePosixPath
from posixpath import normpath

from ansible.errors import AnsibleFilterError


def _paths(app):
    process = app.get('process', {})
    if not (process or 'static' in app or app.get('env', ['.env']) or app.get('auth_users')):
        return
    root = PurePosixPath(app.get('dir', '.'))
    yield root
    if 'repo_dir' in process:
        yield PurePosixPath(process['repo_dir'])
    if process.get('runtime') == 'python':
        yield root / process.get('venv', '.venv')
    if 'static' in app:
        yield root / app['static']['root']


def _roots(apps):
    roots = set()
    for key, app in apps.items():
        for path in _paths(app):
            root = PurePosixPath(normpath(path))
            if root.is_absolute() or '..' in root.parts:
                raise AnsibleFilterError(f'{key}: path outside the application home')
            if not root.parts:
                raise AnsibleFilterError(f'{key}: cannot safely stage a home-directory app')
            roots.add(root)
    return roots


def prepare_apps(apps, source, destination):
    incoming = {k: v for k, v in apps.items() if v['host'] == source}
    resident = {k: v for k, v in apps.items() if v['host'] == destination}
    if not incoming or source == destination:
        raise AnsibleFilterError('Expected a different source with registered apps')
    if any('compose' in app.get('docker', {}) for app in incoming.values()):
        raise AnsibleFilterError('Stage Compose projects separately')
    live = _roots(resident)
    for path in _roots(incoming):
        if any(path.is_relative_to(other) or other.is_relative_to(path) for other in live):
            raise AnsibleFilterError(f'Incoming directory {path} overlaps a resident app')

    live_names = {c['name'] for app in resident.values() for c in app.get('docker', {}).get('containers', [])}
    shared = {name for app in resident.values() for name in app.get('control_scripts', [])}
    staged = {}
    for key, app in incoming.items():
        for container in app.get('docker', {}).get('containers', []):
            if container['name'] in live_names:
                raise AnsibleFilterError(f'{key}: container already assigned on destination')
        staged[key] = dict(app, host=destination)
        if 'control_scripts' in app:
            staged[key]['control_scripts'] = [name for name in app['control_scripts'] if name not in shared]
    return staged


class FilterModule:
    def filters(self):
        return {'prepare_apps': prepare_apps}
