"""One local skill version, distributed to independently owned agent directories."""

from contextlib import closing, contextmanager
import hashlib
import os
import sqlite3
from pathlib import Path

from skills_core import (
    AGENTS, TARGETS, SkillError, SkillLibrary, absolute, component, encode, info, key,
    linked, plain, require,
)


class SharedLibrary(SkillLibrary):
    workspace_ids = ('shared',)

    def __init__(self, data_dir):
        super().__init__(data_dir, 'shared')

    @contextmanager
    def _locked(self, write=False):
        # All libraries use the same BEGIN IMMEDIATE. Read peer paths and
        # reservations from this transaction, never by re-entering a library.
        with super()._locked(write) as (data, peers, txn):
            self._peers = txn.workspaces
            self._records = data['skills']
            self._roots = {}
            for agent in TARGETS:
                peer = self._peers.get(agent, {})
                pinned = next((r['deploy']['root'] for r in peer.get('skills', {}).values()
                               if r['deploy']), None)
                self._roots[agent] = absolute(peer.get('root') or pinned or self._default(agent))
            yield data, peers, txn

    def _root(self, data, peer_roots):
        return self._files

    def _target_root(self, agent):
        root = self._roots[agent]
        others = [p for a, p in self._roots.items() if a != agent]
        require(info(self._base / agent / 'pending.jsonl') is None, 'recovery_required',
                'Check interrupted agent operation')
        return self._checked_root(root, others, target_agent=agent)

    def _record(self, root, rec, **kwargs):
        row = super()._record(root, rec, **kwargs)
        row['installed'] = bool(rec.get('targets'))
        return row

    def _inventory(self, agent, discovered=None):
        root = self._target_root(agent)
        occupied = {'synced': str(root / 'synced')} if agent == 'claude' else {}
        reserved = set()
        for rec in self._records.values():
            if agent in rec.get('targets', {}):
                reserved.add(rec['id'].casefold())
                for name in (rec['id'], rec['name']):
                    occupied[name.casefold()] = str(root / rec['id'])
        for rec in self._peers.get(agent, {}).get('skills', {}).values():
            if rec['deploy']:
                reserved.add(rec['id'].casefold())
                for name in (rec['id'], rec['name']):
                    occupied[name.casefold()] = str(root / rec['id'])
        if info(root):
            for path in root.iterdir():
                occupied[path.name.casefold()] = str(path)
            for item in self._externals(root):
                relative = Path(item['relative_path'])
                if (discovered is not None and item['mode'] != 'link'
                        and not relative.parts[0].startswith('.')
                        and relative.parts[0].casefold() not in reserved):
                    discovered.append({'agent': agent, 'path': item['path'], 'name': item['name']})
                for name in (Path(item['path']).name, item['name']):
                    occupied[name.casefold()] = item['path']
        return occupied

    def _cell(self, rec, agent, occupied):
        path = self._roots[agent] / rec['id']
        old = rec.get('targets', {}).get(agent)
        status = 'off'
        if occupied is None:
            status = 'unavailable'
        elif old:
            if key(Path(old['root'])) != key(path.parent):
                status = 'moved'
            elif info(path) is None:
                status = 'missing'
            else:
                try:
                    self._verify_deploy(path, old)
                    status = old['mode']
                except (OSError, SkillError):
                    status = 'modified'
        else:
            conflict = occupied.get(rec['id'].casefold()) or occupied.get(rec['name'].casefold())
            if conflict:
                status, path = 'external', Path(conflict)
        return {'status': status, 'path': str(path), 'managed': bool(old)}

    @staticmethod
    def import_hints(root):
        """Only suggest mappings backed by an explicit CC Switch skill URL."""
        from skills_sources import _github_spec

        root = absolute(root)
        if root.name.casefold() != 'skills':
            return {}
        folder = Path.home() / '.cc-switch' if root == Path.home() / '.agents' / 'skills' else root.parent
        db = folder / 'cc-switch.db'
        try:
            plain(db, file=True)
            for suffix in ('-shm', '-wal', '-journal'):
                plain(db.with_name(db.name + suffix), file=True, missing=True)
            with closing(sqlite3.connect(db.as_uri() + '?mode=ro', uri=True, timeout=0.5)) as conn:
                conn.execute('PRAGMA query_only=ON')
                conn.execute('PRAGMA trusted_schema=OFF')
                if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='skills' AND type='table'").fetchone():
                    return {}
                fields = {r[1] for r in conn.execute('PRAGMA table_info(skills)')}
                query = 'SELECT directory,repo_owner,repo_name,repo_branch,readme_url FROM skills'
                if 'repo_host' in fields:
                    query += " WHERE repo_host IS NULL OR lower(repo_host) = 'github.com'"
                rows = conn.execute(query + ' LIMIT 4096').fetchall()
        except (sqlite3.Error, OSError, SkillError):
            return {}
        hints = {}
        for directory, owner, repo, branch, readme in rows:
            if not all(isinstance(v, str) and v for v in (directory, owner, repo, branch, readme)):
                continue
            try:
                component(directory)
                url = f'https://github.com/{owner}/{repo}'
                expected = _github_spec({'url': url, 'ref': branch})
                actual = _github_spec({'url': readme})
                if (not readme.endswith('/SKILL.md') or '/blob/' not in readme or
                        actual['url'] != expected['url'] or actual['ref'] != branch):
                    continue
                hints[directory] = actual if directory not in hints else None
            except ValueError:
                continue
        return {k: v for k, v in hints.items() if v}

    def _sources(self, inventory):
        # Reading a link's destination string is enough to suggest a CC Switch
        # folder. Only a user-requested import preview reads its contents.
        suggestions = {}
        for path in set((inventory['codex'] or {}).values()):
            try:
                if not linked(Path(path).lstat()):
                    continue
                target = os.readlink(path)
                if os.name == 'nt':
                    target = target.removeprefix('\\\\?\\')
                dest = absolute(target)
                if dest.name == Path(path).name and dest.parent.name == 'skills' and (
                        dest.parent.parent.name.casefold() in ('.cc-switch', 'ccswitch', 'cc-switch', '.agents')):
                    suggestions[str(dest.parent)] = 'CC Switch / 共享目录'
            except (OSError, SkillError):
                continue
        for folder in ('.cc-switch', '.agents'):
            path = Path.home() / folder / 'skills'
            try:
                if plain(path, missing=True) and any(path.iterdir()):
                    suggestions[str(path)] = 'CC Switch' if folder == '.cc-switch' else '.agents'
            except (OSError, SkillError):
                continue
        for agent in AGENTS:
            if any(not r['deleted'] for r in self._peers.get(agent, {}).get('skills', {}).values()):
                suggestions[str(self._base / agent / 'files')] = agent
        return [{'name': name, 'path': path} for path, name in suggestions.items()]

    def _state(self, data, root):
        inventory = {}
        discovered = []
        for agent in TARGETS:
            try:
                found = []
                inventory[agent] = self._inventory(agent, found)
                discovered.extend(found)
            except (OSError, SkillError):
                inventory[agent] = None
        rows = []
        for rec in data['skills'].values():
            if rec['deleted']:
                continue
            row = self._record(root, rec)
            row['targets'] = {a: self._cell(rec, a, inventory[a]) for a in TARGETS}
            row['revision'] = self._revision(rec)
            try:
                self._verify_tree(self._files / rec['id'], rec['digest'], rec['identity'])
            except (OSError, SkillError):
                row['modified'] = True
            rows.append(row)
        return {'root': str(root), 'skills': sorted(rows, key=lambda r: r['name'].casefold()),
                'presets': [], 'sources': self._sources(inventory), 'discovered': discovered,
                'agents': {a: {'root': str(p), 'available': inventory[a] is not None}
                           for a, p in self._roots.items()}}

    def _revision(self, rec):
        state = [rec['version'], rec['digest'], rec.get('targets', {}),
                 {a: str(p) for a, p in self._roots.items()}]
        return hashlib.sha256(encode(state).encode()).hexdigest()

    def _deploy(self, rec, agent, mode, txn, *, update=False):
        root = self._target_root(agent)
        targets = rec.setdefault('targets', {})
        old = targets.get(agent)
        item = dict(rec, deploy=old)
        if old:
            require(key(root) == key(Path(old['root'])), 'shared_stale', 'Target moved')
        if mode == 'off':
            require(old, 'shared_conflict', 'Not a shared deployment')
            self._disable(root, item, txn)
            del targets[agent]
            return
        if not old or info(root / rec['id']) is None:
            inventory = self._inventory(agent)
            for name in (rec['id'], rec['name']):
                occupied = inventory.get(name.casefold())
                require(not occupied or (old and Path(occupied) == root / rec['id']),
                        'shared_conflict', 'Skill name is already in use')
        if update:
            require(info(root / rec['id']) is not None, 'modified', 'Deployment missing')
        try:
            self._install(root, item, txn, 'link' if mode == 'auto' else mode, change=update)
        except SkillError as exc:
            if mode != 'auto' or exc.code != 'link_unavailable':
                raise
            self._install(root, item, txn, 'copy')
        targets[agent] = item['deploy']

    def _ingest(self, data, root, txn, skill_id, path, source, **kwargs):
        previous = data['skills'].get(skill_id) or {}
        targets = previous.get('targets', {})
        super()._ingest(data, root, txn, skill_id, path, source, **kwargs)
        rec = data['skills'][skill_id]
        rec['targets'] = targets
        if targets and rec['digest'] != previous['digest']:
            for agent, deployment in targets.items():
                if deployment['mode'] == 'copy':
                    self._deploy(rec, agent, 'copy', txn, update=True)
                else:
                    target = self._target_root(agent) / skill_id
                    require(key(target.parent) == key(Path(deployment['root'])), 'shared_stale', 'Target moved')
                    self._verify_deploy(target, deployment)
        return self._record(root, rec)

    def _remove(self, data, root, txn, rec):
        require(not rec.get('targets'), 'deployments_active', 'Disable all targets before deletion')
        super()._remove(data, root, txn, rec)

    def _run(self, data, peer, txn, op, payload):
        if op != 'distribute':
            require(op in ('detail', 'history', 'rollback', 'delete', 'tags'), 'invalid_input',
                    'Unsupported shared operation')
            return super()._run(data, peer, txn, op, payload)
        changes = payload.get('changes')
        require(set(payload) == {'changes', 'confirm'} and payload['confirm'] is True and
                isinstance(changes, list) and 0 < len(changes) <= 256, 'invalid_input', 'Confirm changes')
        seen = set()
        for change in changes:
            require(isinstance(change, dict) and set(change) == {'id', 'revision', 'targets'},
                    'invalid_input', 'Invalid change')
            sid = component(change['id'])
            targets = change['targets']
            require(sid not in seen and isinstance(targets, dict) and targets and
                    all(a in TARGETS and m in ('auto', 'link', 'copy', 'off') for a, m in targets.items()),
                    'invalid_input', 'Invalid selection')
            seen.add(sid)
            rec = self._managed(data, sid)
            require(change['revision'] == self._revision(rec), 'shared_stale', 'Refresh first')
            self._verify_tree(self._files / sid, rec['digest'], rec['identity'])
            for agent, mode in targets.items():
                self._deploy(rec, agent, mode, txn)
        return {'state': self._state(data, self._files)}
