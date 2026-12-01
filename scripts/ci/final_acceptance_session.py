#!/usr/bin/env python3
"""Resumable, source/candidate-bound acceptance evidence; never authorize release.

Only explicit read-only ADB and pinned GitHub Actions observations are executed.
Manual production-app observations are imported and independently reviewable.
"""
from __future__ import annotations

import argparse
import ctypes
import errno
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import selectors
import stat
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from datetime import datetime, timezone

sys.path.insert(0, str(Path(__file__).resolve().parent))
import final_acceptance_campaign as campaign
import r12_device_evidence as device
import r12_release_gate as gate
import r02f_p05_physical_probe as physical

SCHEMA = 'obtainx.final-acceptance.session.v1'
EVENT = 'obtainx.final-acceptance.session-event.v1'
MAX_FILE = 32 * 1024 * 1024
MAX_STORE = 256 * 1024 * 1024
MAX_EVENTS = 2048
SAFE_NAME = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,160}\Z')
PACKAGE_PATH = re.compile(r'/data/app/[A-Za-z0-9_.=+~/\-]+/base\.apk\Z')
KINDS = {'device': ('obtainx.r12.device-matrix.v2', 'lanes'),
         'provider': ('obtainx.final-acceptance.providers.v1', 'providers'),
         'audit': ('obtainx.final-acceptance.promise-review.v1', 'promises')}
ROOT = gate.ROOT


def now():
    return datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z')


def encode(value):
    return (json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False,
                       separators=(',', ':')) + '\n').encode('utf-8')


def digest(data):
    return hashlib.sha256(data).hexdigest()


def strict_json(raw):
    def pairs(items):
        out = {}
        for key, value in items:
            gate.require(key not in out, 'duplicate evidence key')
            out[key] = value
        return out
    def invalid(_):
        raise gate.Refused('nonfinite JSON')
    return json.loads(raw, object_pairs_hook=pairs, parse_constant=invalid)


def safe_dir(path, *, private=False):
    path = path.absolute()
    gate.require(path.is_dir() and not path.is_symlink() and
                 all(not p.is_symlink() for p in path.parents), 'unsafe directory')
    if private:
        s = path.stat()
        gate.require(s.st_uid == os.getuid() and not s.st_mode & 0o077,
                     'session directory must be owned and private')
    return path


def read_bytes(path, *, private=False):
    safe_dir(path.parent, private=private)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as stream:
        before = os.fstat(stream.fileno())
        gate.require(stat.S_ISREG(before.st_mode) and 0 < before.st_size <= MAX_FILE,
                     'unsafe or oversized evidence file')
        if private:
            gate.require(before.st_uid == os.getuid() and before.st_nlink == 1 and
                         not before.st_mode & 0o077, 'unsafe private file')
        raw = stream.read(MAX_FILE + 1)
        after = os.fstat(stream.fileno())
        gate.require(len(raw) == before.st_size <= MAX_FILE and
                     (before.st_size, before.st_mtime_ns, before.st_ctime_ns) ==
                     (after.st_size, after.st_mtime_ns, after.st_ctime_ns), 'evidence changed while reading')
    return raw


def fsync_dir(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def atomic_publish(temporary, path):
    """Publish a completed same-directory file without replacing an entry.

    Android Python may not export os.link. Linux/Android renameat2 provides
    a kernel-atomic no-replace operation; never substitute os.replace or a
    check-then-rename sequence. On other systems retain the hard-link path.
    """
    if sys.platform.startswith(('linux', 'android')):
        rename = getattr(ctypes.CDLL(None, use_errno=True), 'renameat2', None)
        if rename is not None:
            rename.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int,
                               ctypes.c_char_p, ctypes.c_uint)
            rename.restype = ctypes.c_int
            if rename(-100, os.fsencode(temporary), -100, os.fsencode(path), 1) == 0:
                return
            code = ctypes.get_errno()
            if code not in (errno.ENOSYS, errno.EINVAL, errno.EOPNOTSUPP):
                raise OSError(code, os.strerror(code), str(path))
    link = getattr(os, 'link', None)
    if not callable(link):
        raise gate.Refused('atomic no-replace publication unavailable')
    link(temporary, path, follow_symlinks=False)
    temporary.unlink()


def publish(path, raw):
    """Complete file first, then atomically publish it without overwriting."""
    safe_dir(path.parent, private=True)
    gate.require(0 < len(raw) <= MAX_FILE, 'evidence size limit')
    fd, name = tempfile.mkstemp(prefix='.pending-', dir=path.parent)
    temporary = Path(name)
    try:
        with os.fdopen(fd, 'wb') as out:
            out.write(raw)
            out.flush()
            os.fsync(out.fileno())
        atomic_publish(temporary, path)
        fsync_dir(path.parent)
    finally:
        temporary.unlink(missing_ok=True)
    return digest(raw)


def source_identity(root, head):
    ident = gate.identity(root, head)
    gate.require(not gate.git('status', '--porcelain', '--untracked-files=all', root=root),
                 'session requires clean exact checkout')
    return ident


def verified_candidate(root, ident, directory, cert):
    safe_dir(directory)
    before = gate.digest(directory / 'candidate.json')
    candidate = device.verify_candidate(directory, ident, cert, root=root)
    current = gate.hosted_ci(ident['source_sha'], ident['source_tree'])
    gate.require(current == device.load(directory / 'ci.json'), 'candidate hosted proof no longer current')
    gate.require(gate.digest(directory / 'candidate.json') == before, 'candidate changed during verification')
    return candidate, before


def pending(kind):
    return {'status': 'PENDING' if kind == 'audit' else 'PENDING_EXTERNAL',
            'reason': 'No independently reviewed observation recorded'}


def template(kind, ident, candidate, root):
    schema, key = KINDS[kind]
    result = {**ident, 'schema': schema}
    if kind == 'device':
        names = device.LANE_RULES
    elif kind == 'provider':
        names = campaign.provider_inventory(root)
    else:
        inventory = campaign.audit_inventory(root)
        names = [row['id'] for row in inventory['rows']]
        result['historical_audit_sha256'] = inventory['historical_audit_sha256']
    if kind != 'audit':
        result['certificate_sha256'] = candidate['certificate_sha256']
    result[key] = {name: pending(kind) for name in names}
    return result


def initial(root, head, candidate_dir, certificate, session):
    ident = source_identity(root, head)
    candidate, candidate_sha = verified_candidate(root, ident, candidate_dir, certificate)
    safe_dir(session.parent, private=True)
    gate.require(not session.exists() and not session.is_symlink(), 'session already exists; resume it')
    # Reserve the destination exclusively; never replace another directory.
    # Genesis is the final commit marker. An interrupted initialization is
    # refused rather than silently reused; another session path is safe.
    session.mkdir(mode=0o700)
    stage = session
    committed = False
    try:
        (stage / 'events').mkdir(mode=0o700)
        (stage / 'evidence').mkdir(mode=0o700)
        record = {'schema': SCHEMA, 'session_id': secrets.token_hex(16),
                  'created_utc': now(), 'identity': ident, 'candidate_sha256': candidate_sha,
                  'certificate_sha256': certificate, 'salt': secrets.token_hex(32),
                  'device_writes': False, 'release_qualified': False,
                  'publication_authorized': False}
        publish(stage / 'lock', b'acceptance-session-lock\n')
        fsync_dir(stage / 'events')
        fsync_dir(stage / 'evidence')
        gate.require(source_identity(root, head) == ident and
                     gate.digest(candidate_dir / 'candidate.json') == candidate_sha, 'source/candidate moved')
        publish(stage / 'session.json', encode(record))
        committed = True
        fsync_dir(session.parent)
        return record['session_id']
    finally:
        if not committed and not (stage / 'session.json').exists():
            import shutil
            shutil.rmtree(stage)


class Session:
    def __init__(self, root, directory, head, candidate_dir, certificate):
        self.root, self.directory = root, safe_dir(directory, private=True)
        self.head, self.candidate_dir, self.certificate = head, candidate_dir, certificate
        self.events_dir = safe_dir(directory / 'events', private=True)
        self.evidence = safe_dir(directory / 'evidence', private=True)
        self.events = []

    @contextmanager
    def locked(self):
        fd = os.open(self.directory / 'lock', os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            s = os.fstat(fd)
            gate.require(stat.S_ISREG(s.st_mode) and s.st_uid == os.getuid() and
                         s.st_nlink == 1 and not s.st_mode & 0o077, 'unsafe session lock')
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise gate.Refused('session busy') from exc
            self.load()
            yield self
        finally:
            os.close(fd)

    def load(self):
        self.ident = source_identity(self.root, self.head)
        raw = read_bytes(self.directory / 'session.json', private=True)
        self.genesis = strict_json(raw)
        g = self.genesis
        gate.require(g.get('schema') == SCHEMA and g.get('identity') == self.ident and
                     g.get('certificate_sha256') == self.certificate and
                     gate.HEX64.fullmatch(str(g.get('candidate_sha256', ''))) and
                     gate.HEX64.fullmatch(str(g.get('salt', ''))) and
                     re.fullmatch(r'[0-9a-f]{32}', str(g.get('session_id', ''))) and
                     g.get('release_qualified') is False and g.get('publication_authorized') is False,
                     'session identity drift')
        device.utc_timestamp(g['created_utc'])
        self.candidate, sha = verified_candidate(self.root, self.ident, self.candidate_dir, self.certificate)
        gate.require(sha == g['candidate_sha256'], 'candidate changed; start a new session')
        self.tip = digest(raw)
        self.events = []
        self.matrices = {kind: template(kind, self.ident, self.candidate, self.root) for kind in KINDS}
        # A crash between hardlink and unlink may leave one staging link. Only
        # discard owned regular staging entries, never infer committed events.
        for folder in (self.events_dir, self.evidence):
            for path in folder.glob('.pending-*'):
                s = path.lstat()
                gate.require(stat.S_ISREG(s.st_mode) and s.st_uid == os.getuid() and
                             not s.st_mode & 0o077, 'unsafe interrupted staging')
                path.unlink()
            fsync_dir(folder)
        paths = sorted(self.events_dir.iterdir())
        gate.require(len(paths) <= MAX_EVENTS, 'session event limit')
        referenced = set()
        journal_bytes = 0
        last_time = device.utc_timestamp(g['created_utc'])
        for i, path in enumerate(paths, 1):
            gate.require(path.name == f'{i:06d}.json', 'missing or unexpected event')
            data = read_bytes(path, private=True)
            journal_bytes += len(data)
            gate.require(journal_bytes <= MAX_STORE, 'journal size budget exceeded')
            event = strict_json(data)
            gate.require(event.get('schema') == EVENT and event.get('session_id') == g['session_id'] and
                         event.get('candidate_sha256') == sha and event.get('sequence') == i and
                         event.get('previous_sha256') == self.tip and
                         event.get('kind') in ('device-probe', 'provider-probe', 'matrix'), 'journal chain invalid')
            observed = device.utc_timestamp(event['observed_utc'])
            gate.require(observed >= last_time, 'nonmonotonic event time')
            last_time = observed
            self.tip = digest(data)
            self.events.append((self.tip, event))
            if event['kind'] == 'matrix':
                body = event['body']
                gate.require(body['matrix_kind'] in KINDS, 'unknown matrix kind')
                kind = body['matrix_kind']
                key = KINDS[kind][1]
                before = self.matrices[kind]
                matrix = body['matrix']
                changes = sorted(k for k in before[key] if before[key][k] != matrix[key][k])
                gate.require(changes and changes == body['changed_rows'], 'journal transition mismatch')
                for name in changes:
                    old, new = before[key][name], matrix[key][name]
                    if old.get('status') not in ('PENDING','PENDING_EXTERNAL'):
                        gate.require(device.label(body['supersession_reason']) and new.get('status') not in ('PENDING','PENDING_EXTERNAL'), 'invalid historical supersession')
                self.matrices[kind] = matrix
                self.validate_all()
                for ref in evidence_references(kind, matrix[key], self.evidence):
                    referenced.add(reference(ref)[0])
        self.validate_all()
        self.recover_import(referenced)

    def recover_import(self, referenced):
        # Only a durable transaction intent authorizes rollback. Unexplained
        # orphan files are preserved and refused, including a truncated tail.
        intent_path = self.directory / 'import-intent.json'
        for path in self.directory.glob('.pending-*'):
            st = path.lstat()
            gate.require(stat.S_ISREG(st.st_mode) and st.st_uid == os.getuid() and not st.st_mode & 0o077, 'unsafe staging entry')
            path.unlink()
        if intent_path.exists() or intent_path.is_symlink():
            intent = strict_json(read_bytes(intent_path, private=True))
            sequence = intent['sequence']
            gate.require(intent.get('session_id') == self.genesis['session_id'] and type(sequence) is int and 1 <= sequence <= MAX_EVENTS and
                         sequence in (len(self.events), len(self.events)+1), 'unreconciled import intent')
            prior = self.events[sequence-2][0] if sequence > 1 else digest(read_bytes(self.directory/'session.json', private=True))
            gate.require(intent['previous_sha256'] == prior, 'import intent ancestry drift')
            committed = sequence == len(self.events)
            if committed:
                gate.require(self.events[-1][1]['kind'] == 'matrix', 'import intent committed to wrong route')
            for ref in intent['new_evidence']:
                name, sha = reference(ref)
                path = self.evidence / name
                if path.exists() or path.is_symlink():
                    gate.require(digest(read_bytes(path, private=True)) == sha, 'import intent attachment drift')
                    if not committed:
                        gate.require(name not in referenced, 'intent attempts to delete committed evidence')
                        path.unlink()
                    else:
                        gate.require(name in referenced, 'committed intent attachment unreferenced')
                elif committed:
                    raise gate.Refused('committed intent attachment absent')
            fsync_dir(self.evidence)
            intent_path.unlink()
            fsync_dir(self.directory)
        gate.require({p.name for p in self.evidence.iterdir()} == referenced, 'unexplained private evidence; preserve for independent review')

    def validate_all(self):
        for kind, matrix in self.matrices.items():
            self.validate(kind, matrix)
            if kind in ('device', 'provider'):
                for name, row in matrix[KINDS[kind][1]].items():
                    if row.get('status') in ('PASS', 'FAIL'):
                        self.check_probe_binding(kind, name, row)
        # Revalidate all current referenced private bytes, including attachment
        # integrity and duplicate-content checks across distinct matrices.
        all_names, all_hashes = set(), set()
        for kind, matrix in self.matrices.items():
            for ref in evidence_references(kind, matrix[KINDS[kind][1]], self.evidence):
                name, sha = ref['path'], ref['sha256']
                gate.require(name.casefold() not in all_names and sha not in all_hashes,
                             'evidence reused between independent reviews')
                all_names.add(name.casefold()); all_hashes.add(sha)
                gate.require(digest(read_bytes(self.evidence / name, private=True)) == sha,
                             'private evidence changed')

    def validate(self, kind, matrix):
        if kind == 'device':
            return device.verify_matrix(self.candidate, matrix, self.evidence)
        if kind == 'provider':
            return campaign.provider_review(self.candidate, matrix, self.evidence, self.root)
        return campaign.promise_review(self.ident, campaign.audit_inventory(self.root), matrix, self.evidence)

    def append(self, kind, body):
        gate.require(len(self.events) < MAX_EVENTS, 'session event limit')
        # Exact retries adopt the committed event, not duplicate the mutation.
        if self.events and self.events[-1][1]['kind'] == kind and self.events[-1][1]['body'] == body:
            return self.tip, 'ADOPTED'
        gate.require(source_identity(self.root, self.head) == self.ident and
                     gate.digest(self.candidate_dir / 'candidate.json') == self.genesis['candidate_sha256'],
                     'source/candidate changed before receipt')
        record = {'schema': EVENT, 'session_id': self.genesis['session_id'],
                  'candidate_sha256': self.genesis['candidate_sha256'], 'sequence': len(self.events)+1,
                  'previous_sha256': self.tip, 'observed_utc': now(), 'kind': kind, 'body': body}
        raw = encode(record)
        gate.require(sum(p.stat().st_size for p in self.events_dir.iterdir()) + len(raw) <= MAX_STORE, 'journal size budget exceeded')
        import io
        gate.scan_stream(io.BytesIO(raw), 'acceptance event')
        sha = publish(self.events_dir / f'{record["sequence"]:06d}.json', raw)
        self.events.append((sha, record)); self.tip = sha
        return sha, 'RECORDED'

    def summary(self):
        counts = {}
        for kind, matrix in self.matrices.items():
            rows = matrix[KINDS[kind][1]]
            counts[kind] = {status: sum(row['status'] == status for row in rows.values())
                            for status in sorted({row['status'] for row in rows.values()})}
            counts[kind]['total'] = len(rows)
        return {'session_id': self.genesis['session_id'], 'source_sha': self.head,
                'source_tree': self.ident['source_tree'], 'candidate_sha256': self.genesis['candidate_sha256'],
                'event_count': len(self.events), 'tip_sha256': self.tip, 'recorded_status_counts': counts,
                'device_probe_count': sum(e['kind'] == 'device-probe' for _, e in self.events),
                'provider_probe_count': sum(e['kind'] == 'provider-probe' for _, e in self.events),
                'independent_review': 'PENDING', 'device_acceptance': 'NOT_ESTABLISHED',
                'release_qualified': False, 'publication_authorized': False}

    def import_matrix(self, kind, path, evidence_dir, *, supersede=None):
        incoming = strict_json(read_bytes(path))
        schema, key = KINDS[kind]
        old = self.matrices[kind]
        gate.require(incoming.get('session_id') == self.genesis['session_id'] and
                     incoming.get('candidate_sha256') == self.genesis['candidate_sha256'] and
                     all(incoming.get(k) == v for k,v in old.items() if k != key), 'matrix identity drift')
        rows = incoming.get(key)
        gate.require(isinstance(rows, dict) and rows and set(rows) <= set(old[key]), 'unknown or empty matrix rows')
        if supersede is not None:
            gate.require(device.label(supersede), 'invalid supersession reason')
        combined = {**old, key: dict(old[key])}
        changed = {}
        for name, row in rows.items():
            previous = old[key][name]
            if row == previous:
                continue
            gate.require(isinstance(row, dict), 'invalid row')
            gate.require(previous == pending(kind) or previous.get('status') in ('PENDING','PENDING_EXTERNAL') or
                         supersede is not None, 'existing reviewed row requires explicit supersession')
            # Never erase completed evidence through a pending placeholder.
            gate.require(not (previous.get('status') not in ('PENDING','PENDING_EXTERNAL') and
                         row.get('status') in ('PENDING','PENDING_EXTERNAL')), 'reviewed row cannot regress to pending')
            combined[key][name] = row
            changed[name] = row
        if not changed:
            return self.tip, 'ADOPTED'
        src = safe_dir(evidence_dir)
        # An interruption can leave unreferenced files; load() reclaims
        # them only after verifying all committed snapshots.
        refs = list(evidence_references(kind, changed, src))
        new = {}
        for ref in refs:
            name, sha = reference(ref)
            path = self.evidence / name
            if not path.exists() and not path.is_symlink():
                gate.require(name not in new or new[name] == sha, 'contradictory evidence reference')
                new[name] = sha
        intent_path = self.directory / 'import-intent.json'
        publish(intent_path, encode({'session_id': self.genesis['session_id'], 'sequence': len(self.events)+1,
                                    'previous_sha256': self.tip, 'new_evidence': [{'path': n, 'sha256': h} for n,h in sorted(new.items())]}))
        created = []
        next_event = self.events_dir / f'{len(self.events)+1:06d}.json'
        try:
            for ref in refs:
                if self.copy(ref, src):
                    created.append(self.evidence / reference(ref)[0])
            result = self._commit_matrix(kind, combined, changed, supersede)
            intent_path.unlink()
            fsync_dir(self.directory)
            return result
        except BaseException:
            if not next_event.exists():
                for path in created:
                    path.unlink(missing_ok=True)
                fsync_dir(self.evidence)
                intent_path.unlink(missing_ok=True)
                fsync_dir(self.directory)
            raise

    def _commit_matrix(self, kind, combined, changed, supersede):
        # Positive device/provider assertions must reference an exact real
        # device probe in this session, not merely a candidate JSON digest.
        if kind in ('device','provider'):
            for name, row in changed.items():
                if row.get('status') in ('PASS','FAIL'):
                    self.check_probe_binding(kind, name, row)
        self.validate(kind, combined)
        previous = self.matrices[kind]
        self.matrices[kind] = combined
        try:
            self.validate_all()
            return self.append('matrix', {'matrix_kind': kind, 'matrix': combined,
                                          'changed_rows': sorted(changed), 'supersession_reason': supersede})
        except BaseException:
            self.matrices[kind] = previous
            raise

    def copy(self, ref, source):
        name, sha = reference(ref)
        raw = read_bytes(source / name)
        gate.require(digest(raw) == sha, 'evidence digest mismatch')
        # Refuse recognized token/private-key signatures, including in logs.
        import io
        gate.scan_stream(io.BytesIO(raw), 'acceptance attachment')
        dst = self.evidence / name
        if dst.exists() or dst.is_symlink():
            gate.require(digest(read_bytes(dst, private=True)) == sha, 'immutable evidence name collision')
            return
        total = sum(p.stat().st_size for p in self.evidence.iterdir() if p.is_file() and not p.is_symlink())
        gate.require(total + len(raw) <= MAX_STORE, 'session evidence budget exceeded')
        publish(dst, raw)
        return True

    def check_probe_binding(self, kind, name, row):
        probe_sha = row.get('device_probe_sha256')
        candidates = [e for sha,e in self.events if sha == probe_sha and e['kind'] == 'device-probe']
        gate.require(len(candidates) == 1, 'missing session device observation')
        proof = candidates[0]['body']
        gate.require(proof['apk'] == row.get('apk') and proof['candidate_package_state']['apk_sha256'] == row.get('apk_sha256'),
                     'device probe tested different candidate')
        if kind == 'device':
            gate.require(proof['lane'] == name and proof['profile']['android_sdk'] == row.get('android_sdk') and
                         proof['device_kind'] == row.get('device_kind') and proof['abi'] == row.get('abi'),
                         'device lane differs from recorded probe')
        else:
            gate.require(proof['lane'] == 'live-providers', 'provider proof requires live-providers device lane')
        for ref in row['observations'].values():
            obj = strict_json(read_bytes(self.evidence / reference(ref)[0], private=True))
            gate.require(obj.get('session_id') == self.genesis['session_id'] and
                         obj.get('device_probe_sha256') == probe_sha and
                         obj.get('candidate_package_state') == proof['candidate_package_state'] and
                         device.utc_timestamp(obj['observed_utc']) >= device.utc_timestamp(candidates[0]['observed_utc']),
                         'observation not bound to session probe')


def reference(ref):
    gate.require(isinstance(ref, dict), 'invalid evidence reference')
    name, sha = ref.get('path'), ref.get('sha256')
    gate.require(isinstance(name, str) and SAFE_NAME.fullmatch(name) and '..' not in name and
                 isinstance(sha,str) and gate.HEX64.fullmatch(sha), 'invalid evidence identity')
    return name, sha


def evidence_references(kind, rows, directory):
    for row in rows.values():
        gate.require(isinstance(row, dict), 'invalid row')
        if kind == 'audit':
            for ref in row.get('evidence', []):
                reference(ref); yield ref
        elif row.get('status') in ('PASS','FAIL'):
            observations = row.get('observations')
            gate.require(isinstance(observations,dict), 'observations absent')
            for ref in observations.values():
                name, sha = reference(ref)
                raw = read_bytes(directory / name)
                gate.require(digest(raw) == sha, 'observation digest mismatch')
                obj = strict_json(raw)
                yield ref
                attachments = obj.get('attachments')
                gate.require(isinstance(attachments,list) and 1 <= len(attachments) <= 8, 'missing attachments')
                for attachment in attachments:
                    reference(attachment); yield attachment


def adb_hash(serial, path, max_bytes, timeout=120):
    gate.require(PACKAGE_PATH.fullmatch(path) and '..' not in Path(path).parts and
                 re.fullmatch(r'[A-Za-z0-9._:-]{1,60}', serial) and 0 < max_bytes <= gate.MAX_APK,
                 'unsafe read-only APK path or size')
    argv = ['adb','-s',serial,'exec-out','cat',path]
    child = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    h, count, deadline = hashlib.sha256(), 0, time.monotonic()+timeout
    try:
        with selectors.DefaultSelector() as sel:
            sel.register(child.stdout, selectors.EVENT_READ)
            while True:
                remaining = deadline-time.monotonic()
                gate.require(remaining > 0 and sel.select(remaining), 'APK read deadline exceeded')
                data = os.read(child.stdout.fileno(), 1024*1024)
                if not data:
                    break
                count += len(data)
                gate.require(count <= max_bytes, 'installed APK exceeds candidate size')
                h.update(data)
        gate.require(child.wait(timeout=max(.1, deadline-time.monotonic())) == 0 and count > 0,
                     'read-only APK transfer failed')
        return h.hexdigest(), count
    finally:
        if child.poll() is None:
            child.kill(); child.wait()
        child.stdout.close()


def probe_device(session, lane, serial, ack, apk):
    gate.require(lane in device.LANE_RULES and ack == 'I_AUTHORIZE_READ_ONLY_DEVICE_PROBE', 'explicit device acknowledgement required')
    profile = physical.profile(serial, ack)
    backend, kind, _ = device.LANE_RULES[lane]
    info = session.candidate['apks'].get(apk)
    gate.require(info and info['abi'] in profile['supported_abis'] and
                 (lane != 'api36-system' or profile['android_sdk'] == 36), 'candidate ABI or SDK incompatible')
    def q(*args):
        return physical.adb(serial,*args)
    flags = {q('shell','getprop','ro.kernel.qemu'), q('shell','getprop','ro.boot.qemu')} - {''}
    gate.require(flags <= {'0','1'} and len(flags) <= 1 and ('1' in flags) == (kind == 'emulator') and 26 <= profile['android_sdk'] <= 100, 'device kind or SDK incompatible')
    first = q('shell','pm','path','--user','0',gate.PACKAGE)
    gate.require(first.startswith('package:') and '\n' not in first, 'candidate is absent or split')
    path = first.removeprefix('package:')
    sha, count = adb_hash(serial,path,info['bytes'])
    gate.require(sha == info['sha256'] and count == info['bytes'], 'installed candidate APK differs from signed bytes')
    gate.require(q('shell','pm','path','--user','0',gate.PACKAGE) == first and q('get-state') == 'device' and
                 physical.profile(serial,ack) == profile, 'device changed during observation')
    # Verify exact bytes independently; the verified signed candidate metadata
    # is then applicable to those bytes, not an arbitrary version label.
    state = {'package': info['package'], 'version_code': info['version_code'],
             'certificate_sha256': info['certificate_sha256'], 'apk_sha256': sha, 'independently_observed': True}
    serial_hash = digest((session.genesis['salt']+'\0'+serial).encode())
    return {'lane': lane, 'backend': backend, 'device_kind': kind, 'apk': apk, 'abi': info['abi'],
            'device_fingerprint': serial_hash, 'profile': profile, 'candidate_package_state': state,
            'runtime_outcome': 'NOT_ESTABLISHED', 'device_writes': False}


def parser():
    p = argparse.ArgumentParser(description=__doc__)
    for key in ('head','session','candidate','expected-cert'):
        p.add_argument('--'+key,required=True,type=Path if key in ('session','candidate') else str)
    sub = p.add_subparsers(dest='action',required=True)
    sub.add_parser('init'); sub.add_parser('status')
    guide = sub.add_parser('guide'); guide.add_argument('--output', type=Path, required=True)
    show = sub.add_parser('template'); show.add_argument('kind',choices=KINDS); show.add_argument('--output',type=Path,required=True)
    imp = sub.add_parser('import'); imp.add_argument('kind',choices=KINDS); imp.add_argument('--matrix',type=Path,required=True)
    imp.add_argument('--evidence-dir',type=Path,required=True); imp.add_argument('--supersede',help='Explicit reason to replace a reviewed row; history retained')
    dev = sub.add_parser('probe-device'); dev.add_argument('--lane',choices=device.LANE_RULES,required=True)
    for key in ('serial','ack','apk'):
        dev.add_argument('--'+key,required=True)
    provider = sub.add_parser('probe-provider')
    for key in ('provider-repo','branch','workflow','provider-head'):
        provider.add_argument('--'+key,required=True)
    for key in ('run-id','run-attempt','artifact-id'):
        provider.add_argument('--'+key,required=True,type=int)
    provider.add_argument('--download-verify',action='store_true')
    provider.add_argument('--ack',required=True)
    return p


def execute(args, root=ROOT):
    if args.action == 'init':
        return {'session_id': initial(root,args.head,args.candidate,args.expected_cert,args.session), 'state':'INITIALIZED'}
    with Session(root,args.session,args.head,args.candidate,args.expected_cert).locked() as session:
        if args.action == 'status':
            return session.summary()
        if args.action in ('guide', 'template'):
            gate.require(not args.output.absolute().is_relative_to(session.directory), 'export must be outside internal session')
        if args.action == 'guide':
            doc = {'session_id': session.genesis['session_id'], 'candidate_sha256': session.genesis['candidate_sha256'],
                   'identity': session.ident, 'device_lanes': device.LANE_RULES,
                   'providers': campaign.provider_inventory(root), 'provider_checks': campaign.PROVIDER_CHECKS,
                   'audit': campaign.audit_inventory(root)}
            return {'sha256': publish(args.output, encode(doc)), 'state': 'PRIVATE_GUIDE_EXPORTED'}
        if args.action == 'template':
            doc = {**session.matrices[args.kind], 'session_id':session.genesis['session_id'],
                   'candidate_sha256':session.genesis['candidate_sha256']}
            return {'sha256':publish(args.output,encode(doc)), 'state':'PRIVATE_TEMPLATE_EXPORTED'}
        if args.action == 'import':
            sha, state = session.import_matrix(args.kind,args.matrix,args.evidence_dir,supersede=args.supersede)
        elif args.action == 'probe-device':
            sha, state = session.append('device-probe',probe_device(session,args.lane,args.serial,args.ack,args.apk))
        elif args.action == 'probe-provider':
            gate.require(args.ack == 'I_AUTHORIZE_PINNED_PROVIDER_PROBE','explicit provider acknowledgement required')
            args.action = 'provider'
            result = campaign.execute(args,session.ident)
            sha, state = session.append('provider-probe',result)
        else:
            raise gate.Refused('unknown session action')
        return {'receipt_sha256':sha, 'state':state, **session.summary()}


def main():
    args = parser().parse_args()
    os.environ['GIT_NO_REPLACE_OBJECTS'] = '1'
    try:
        result = execute(args)
        print(json.dumps({**result, 'release_qualified':False, 'publication_authorized':False},sort_keys=True,allow_nan=False))
        return 0
    except (campaign.actions.Refused, RuntimeError, OSError, ValueError, KeyError, TypeError, AttributeError, IndexError, subprocess.TimeoutExpired):
        # Fixed category; never emit an unredacted source URL, ADB serial,
        # token, path, exception or private receipt body.
        print(json.dumps({'state':'REFUSED_OR_UNAVAILABLE','release_qualified':False,'publication_authorized':False},sort_keys=True))
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
