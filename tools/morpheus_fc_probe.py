#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
# Copyright (c) 2026 Pawel Wladzinski <pawel.wladzinski@vayana.pl>
"""Bounded, GET-only Morpheus probe for host FC/storage evidence.

Purpose: find out whether, and where, the Morpheus API exposes per-host
Fibre Channel port, HBA, LUN path or mount state that the datastore-level
multipath counters do not cover. It does not assume any FC endpoint exists.

Example:
  morpheus_fc_probe.py --url https://morpheus.example.com --server-id 12 \
      --server-id 13 --cluster-id 3 [--datastore-id 7] [--extra-path /api/...]

* Only GET requests; redirects are not followed; no cookies are sent.
* At most --max-requests requests (default 40, never more than 60) and 180 s.
* The token is prompted without echo and is never written.
* The report records the structure of every response (key paths and types)
  and the sanitized values of storage/FC-related objects only. Credential-like
  keys are omitted. WWN/WWPN/WWID-like identifiers, IP/MAC addresses and
  resource names are replaced by per-run pseudonyms: equal identifiers map to
  the same pseudonym inside one report, even when formatted differently, and
  cannot be linked across runs. Status words, enum codes, counters and
  timestamps are kept because they are the evidence being sought.
* Non-JSON responses (for example a login page) are reported by status,
  content type and size only.
Review the report before sharing it.
"""
import argparse
import getpass
import hashlib
import hmac
import ipaddress
import json
import math
import os
from pathlib import Path
import re
import secrets
import ssl
import sys
import tempfile
import time
from datetime import datetime, timezone
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, build_opener, HTTPSHandler, HTTPRedirectHandler

VERSION = '0.1.0'
MAX_BODY = 16 * 1024 * 1024
HARD_REQUEST_LIMIT = 60
MAX_SCHEMA_PATHS = 3000
MAX_EVIDENCE = 600

SECRET_KEY = re.compile(r'pass(word|wd|phrase)?|secret|token|api_?key|private|credential|cookie|auth|session|hash|^key$|Key$', re.I)
IDENTITY_KEY = re.compile(r'^(name|displayName|hostname|hostName|fqdn|externalName|serverName|'
                          r'description|externalId|internalId|uniqueId|uuid|serialNumber|serial|'
                          r'iqn|initiatorName|iScsiInitiatorName|macAddress|mac|ipAddress|'
                          r'internalIp|externalIp|sshHost|address|path|mountPoint|devicePath|'
                          r'sharePath|fileName|vendor|model)$', re.I)
STORAGE_KEY = re.compile(r'wwpn|wwnn|wwn|wwid|fibre|fiber|(^|[^a-z])fc([^a-z]|$)|^fc|hba|multipath|'
                         r'path|port|lun|scsi|target|initiator|bypass|mount|storage|datastore|'
                         r'link|carrier|speed|online|failed|active|state|status', re.I)
STORAGE_VALUE = re.compile(r'bypass|fibre|fiber|(^|[^a-z])fc([^a-z]|$)|hba|multipath|wwpn|wwnn|'
                           r'qla|lpfc|qlogic|emulex|brocade|linkdown|link ?down|offline|faulty|'
                           r'failed|failure|degraded|mounted|withdraw', re.I)
WWN_VALUE = re.compile(r'^(0x)?(?:[0-9a-f]{2}[:\-]){7}[0-9a-f]{2}$|^(0x)?[0-9a-f]{16}$|'
                       r'^(0x|naa\.|eui\.)?3?[0-9a-f]{32}$|^(0x|naa\.|eui\.)?[0-9a-f]{16}$', re.I)
MAC_VALUE = re.compile(r'^(?:[0-9a-f]{2}[:\-]){5}[0-9a-f]{2}$', re.I)
IPV4_VALUE = re.compile(r'(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?![\d.])')
DEVICE_NAME = re.compile(r'^[A-Za-z]{1,12}[0-9]{0,4}(?:[:._\-][0-9]{1,4}){0,4}$')
PATH_SEGMENT = re.compile(r'^[A-Za-z0-9._~\-]+$')


def now():
    return datetime.now(timezone.utc).isoformat()


class Pseudonyms:
    """Per-run keyed pseudonyms; the key is never written."""
    def __init__(self, key=None):
        self.key = key or secrets.token_bytes(32)

    def make(self, kind, value):
        digest = hmac.new(self.key, (kind + '\0' + value).encode('utf-8', 'replace'), hashlib.sha256)
        return kind + ':' + digest.hexdigest()[:10]

    def wwn(self, value):
        text = value.strip()
        normalized = re.sub(r'^(0x|naa\.|eui\.)', '', text.lower())
        normalized = re.sub(r'[:\-]', '', normalized)
        separator = ':' if ':' in text else '-' if '-' in text else 'none'
        case = 'upper' if text.upper() == text and text.lower() != text else 'lower' if text.lower() == text and text.upper() != text else 'digits/mixed'
        prefix = re.match(r'^(0x|naa\.|eui\.)', text.lower())
        return {'pseudonym': self.make('wwn', normalized),
                'format': {'hex_digits': len(normalized), 'separator': separator, 'case': case,
                           'prefix': prefix.group(1) if prefix else None}}


def is_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and (not isinstance(value, float) or math.isfinite(value))


def sanitize_scalar(key, value, names):
    """Return a JSON-safe sanitized form of one scalar value."""
    if value is None or isinstance(value, bool) or is_number(value):
        return value
    if not isinstance(value, str):
        return '[' + type(value).__name__ + ']'
    if SECRET_KEY.search(str(key)):
        return '[omitted]'
    text = value.strip()
    if WWN_VALUE.match(text):
        return names.wwn(text)
    if MAC_VALUE.match(text):
        return names.make('mac', text.lower().replace('-', ':'))
    if IDENTITY_KEY.match(str(key)) and not DEVICE_NAME.match(text):
        return names.make('id', text)
    if ':' in text:
        try:
            return names.make('ip', str(ipaddress.IPv6Address(text.split('%')[0])))
        except ValueError:
            pass
    text = IPV4_VALUE.sub(lambda m: names.make('ip', m.group(0)), text)
    # Long free text can contain topology; keep a bounded prefix only.
    return text if len(text) <= 160 else text[:160] + '...[truncated]'


def walk_schema(value, path, schema):
    """Collect key paths and their types without values."""
    if len(schema) >= MAX_SCHEMA_PATHS:
        return
    kind = type(value).__name__
    entry = schema.setdefault(path or '$', {'types': set(), 'count': 0})
    entry['types'].add(kind)
    entry['count'] += 1
    if isinstance(value, dict):
        for key, child in list(value.items())[:300]:
            child_path = (path + '.' if path else '') + str(key)[:100]
            if SECRET_KEY.search(str(key)):
                child_entry = schema.setdefault(child_path, {'types': set(), 'count': 0})
                child_entry['types'].add(type(child).__name__)
                child_entry['count'] += 1
                child_entry['omitted'] = True
                continue
            walk_schema(child, child_path, schema)
    elif isinstance(value, list):
        for child in value[:200]:
            walk_schema(child, path + '[]', schema)


def schema_report(schema):
    result = []
    for path in sorted(schema):
        entry = schema[path]
        item = {'path': path, 'types': sorted(entry['types']), 'count': entry['count']}
        if entry.get('omitted'):
            item['value_omitted'] = 'credential-like key'
        result.append(item)
    return result


def storage_relevant(obj):
    for key, value in obj.items():
        if SECRET_KEY.search(str(key)):
            continue
        if STORAGE_KEY.search(str(key)) and not isinstance(value, (dict, list)):
            # Plain generic keys such as "status" alone are not enough on every
            # object; require a storage-specific key or value in the same object.
            if not re.fullmatch(r'(status|state|active|online|statusMessage|speed|link\w*)', str(key), re.I):
                return True
        if isinstance(value, str) and (STORAGE_VALUE.search(value) or WWN_VALUE.match(value.strip())):
            return True
    return False


def collect_evidence(value, path, names, evidence, parent_relevant=False):
    """Export sanitized scalars of storage/FC-related objects with their path."""
    if len(evidence) >= MAX_EVIDENCE:
        return
    if isinstance(value, dict):
        relevant = parent_relevant or storage_relevant(value)
        if relevant:
            scalars = {str(k)[:100]: sanitize_scalar(k, v, names) for k, v in list(value.items())[:150]
                       if not isinstance(v, (dict, list))}
            nested = {str(k)[:100]: type(v).__name__ + ('[' + str(len(v)) + ']' if isinstance(v, list) else '')
                      for k, v in list(value.items())[:150] if isinstance(v, (dict, list))}
            evidence.append({'path': path or '$', 'values': scalars, 'nested': nested})
        for key, child in list(value.items())[:300]:
            if SECRET_KEY.search(str(key)):
                continue
            key_relevant = bool(re.search(r'wwpn|wwnn|wwid|fibre|fiber|hba|multipath|lun|scsi|(^|[^a-z])fc([^a-z]|$)|^fc', str(key), re.I))
            collect_evidence(child, (path + '.' if path else '') + str(key)[:100], names, evidence, key_relevant)
    elif isinstance(value, list):
        for index, child in enumerate(value[:200]):
            collect_evidence(child, path + '[' + str(index) + ']', names, evidence, parent_relevant)


def bypass_locations(value, path=''):
    """Key paths whose scalar value mentions 'bypass' (case-insensitive)."""
    found = []
    if isinstance(value, dict):
        for key, child in list(value.items())[:300]:
            if not SECRET_KEY.search(str(key)):
                found.extend(bypass_locations(child, (path + '.' if path else '') + str(key)[:100]))
    elif isinstance(value, list):
        for child in value[:200]:
            found.extend(bypass_locations(child, path + '[]'))
    elif isinstance(value, str) and 'bypass' in value.lower():
        found.append(path or '$')
    return sorted(set(found))[:100]


def validate_extra_path(value):
    """Allow a same-appliance absolute path only; never another host."""
    parts = urlsplit(value)
    if (parts.scheme or parts.netloc or parts.fragment or not value.startswith('/') or value.startswith('//')
            or '\\' in value or any(c in value for c in '\r\n\t ')):
        raise ValueError('extra path must be an absolute path on the same appliance, e.g. /api/...')
    segments = [s for s in parts.path.split('/') if s]
    if not segments or any(s in ('.', '..') or not PATH_SEGMENT.match(s) for s in segments):
        raise ValueError('extra path contains unsupported segments')
    if parts.query and SECRET_KEY.search(parts.query):
        raise ValueError('extra path query must not carry credentials')
    return value


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class Probe:
    def __init__(self, base, token, insecure=False, timeout=15, budget=180, max_requests=40, names=None, opener=None):
        self.base, self.token = base.rstrip('/'), token
        self.timeout, self.deadline = timeout, time.monotonic() + budget
        self.max_requests = min(max_requests, HARD_REQUEST_LIMIT)
        self.calls, self.entries = 0, []
        self.names = names or Pseudonyms()
        self.opener = opener or build_opener(NoRedirect(), HTTPSHandler(context=
            ssl._create_unverified_context() if insecure else ssl.create_default_context()))

    def fetch(self, path, **query):
        if self.calls >= self.max_requests or time.monotonic() >= self.deadline:
            return None, {'status': 'skipped', 'reason': 'request or time budget exhausted'}
        self.calls += 1
        url = self.base + path + (('&' if '?' in path else '?') + urlencode(query) if query else '')
        request = Request(url, headers={'Authorization': 'Bearer ' + self.token,
                                        'Accept': 'application/json'}, method='GET')
        started = time.monotonic()
        try:
            with self.opener.open(request, timeout=min(self.timeout, max(.1, self.deadline - time.monotonic()))) as response:
                body = response.read(MAX_BODY + 1)
                meta = {'http': response.status,
                        'content_type': (response.headers.get('Content-Type') if getattr(response, 'headers', None) else None),
                        'bytes': len(body), 'seconds': round(time.monotonic() - started, 3)}
        except HTTPError as exc:
            meta = {'status': 'http_error', 'http': exc.code, 'seconds': round(time.monotonic() - started, 3)}
            if 300 <= exc.code < 400:
                location = urlsplit(exc.headers.get('Location') or '') if exc.headers else None
                meta['redirect_path'] = location.path[:200] if location else None
                meta['interpretation'] = 'redirect not followed; may indicate a browser-session-only page'
            return None, meta
        except (URLError, TimeoutError, OSError):
            return None, {'status': 'connection_error', 'reason': 'connection, TLS or timeout failure'}
        if len(body) > MAX_BODY:
            return None, {**meta, 'status': 'error', 'reason': 'response exceeds 16 MiB'}
        try:
            obj = json.loads(body)
        except (ValueError, UnicodeError):
            return None, {**meta, 'status': 'not_json', 'reason': 'body not stored'}
        if isinstance(obj, dict) and obj.get('success') is False:
            return obj, {**meta, 'status': 'api_failure'}
        return obj, {**meta, 'status': 'ok'}

    def probe(self, label, path, context=None, **query):
        print('GET ' + path, file=sys.stderr)
        obj, meta = self.fetch(path, **query)
        entry = {'label': label, 'path': path, 'query': {k: str(v) for k, v in query.items()},
                 'context': context, 'checked_at': now(), **meta}
        if obj is not None:
            schema = {}
            walk_schema(obj, '', schema)
            evidence = []
            collect_evidence(obj, '', self.names, evidence)
            entry['schema'] = schema_report(schema)
            entry['schema_truncated'] = len(schema) >= MAX_SCHEMA_PATHS
            entry['storage_evidence'] = evidence
            entry['storage_evidence_truncated'] = len(evidence) >= MAX_EVIDENCE
            entry['bypass_value_paths'] = bypass_locations(obj)
            if isinstance(obj, dict) and isinstance(obj.get('meta'), dict):
                entry['pagination'] = {k: obj['meta'][k] for k in ('total', 'size', 'max', 'offset')
                                       if is_number(obj['meta'].get(k))}
        self.entries.append(entry)
        return obj


def positive_ids(values, label, limit):
    values = values or []
    if len(values) > limit or any(v <= 0 for v in values):
        raise ValueError(label + ': at most ' + str(limit) + ' positive IDs')
    return list(dict.fromkeys(values))


def run(probe, server_ids, cluster_ids, datastore_ids, extra_paths):
    for sid in server_ids:
        probe.probe('host_detail', '/api/servers/' + str(sid), {'server_id': sid})
        probe.probe('host_devices', '/api/servers/' + str(sid) + '/devices', {'server_id': sid})
    for cid in cluster_ids:
        probe.probe('cluster_detail', '/api/clusters/' + str(cid), {'cluster_id': cid})
        probe.probe('cluster_datastores', '/api/clusters/' + str(cid) + '/datastores', {'cluster_id': cid}, max=100)
        probe.probe('cluster_servers', '/api/clusters/' + str(cid) + '/servers', {'cluster_id': cid}, max=100)
    for did in datastore_ids:
        probe.probe('datastore_detail', '/api/datastores/' + str(did), {'datastore_id': did})
    probe.probe('storage_servers', '/api/storage-servers', None, max=100)
    for path in extra_paths:
        probe.probe('operator_supplied_path', path, {'note': 'path observed in the UI; tested with the API token only'})


def write_report(path, report, token):
    def redact(value):
        if isinstance(value, str):
            return value.replace(token, '[REDACTED]') if token else value
        if isinstance(value, dict):
            return {redact(k): redact(v) for k, v in value.items()}
        if isinstance(value, list):
            return [redact(v) for v in value]
        return value
    text = json.dumps(redact(report), ensure_ascii=False, indent=2, allow_nan=False)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent, delete=False) as handle:
            temporary = handle.name
            os.chmod(temporary, 0o600)
            handle.write(text + '\n')
        os.replace(temporary, path)
        temporary = None
    finally:
        if temporary and os.path.exists(temporary):
            os.unlink(temporary)


def summary(entries):
    lines = []
    for entry in entries:
        lines.append('%-24s %-45s %-12s http=%s evidence=%s bypass_paths=%s' % (
            entry['label'], entry['path'][:45], entry.get('status'), entry.get('http'),
            len(entry.get('storage_evidence', [])), len(entry.get('bypass_value_paths', []))))
    return '\n'.join(lines)


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--url', required=True, help='Manager HTTPS base URL without /api')
    parser.add_argument('--server-id', type=int, action='append', required=True, help='Affected hypervisor host ID (1..10 times)')
    parser.add_argument('--cluster-id', type=int, action='append', help='HVM cluster ID (up to 5 times)')
    parser.add_argument('--datastore-id', type=int, action='append', help='Datastore ID (up to 10 times)')
    parser.add_argument('--extra-path', action='append', help='Same-appliance GET path seen in the UI Network panel, IDs included (up to 5 times)')
    parser.add_argument('--insecure', action='store_true', help='Disable TLS certificate validation explicitly')
    parser.add_argument('--max-requests', type=int, default=40, help='Request budget, 1..60 (default 40)')
    parser.add_argument('--output', type=Path, default=Path.home() / 'tmp' / ('morpheus_fc_probe_' + datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S') + '.json'))
    args = parser.parse_args(argv)
    parsed = urlsplit(args.url)
    if (parsed.scheme != 'https' or not parsed.hostname or parsed.username or parsed.password
            or parsed.query or parsed.fragment or parsed.path not in ('', '/')):
        parser.error('url must be https://hostname[:port], without path/query/credentials')
    if not 1 <= args.max_requests <= HARD_REQUEST_LIMIT:
        parser.error('max-requests must be 1..%d' % HARD_REQUEST_LIMIT)
    try:
        args.server_id = positive_ids(args.server_id, 'server-id', 10)
        args.cluster_id = positive_ids(args.cluster_id, 'cluster-id', 5)
        args.datastore_id = positive_ids(args.datastore_id, 'datastore-id', 10)
        extra = args.extra_path or []
        if len(extra) > 5:
            raise ValueError('extra-path: at most 5 paths')
        args.extra_path = [validate_extra_path(v) for v in extra]
    except ValueError as exc:
        parser.error(str(exc))
    return args


def main(argv=None):
    args = parse_args(argv)
    token = getpass.getpass('Morpheus API token (not stored): ')
    if not token or '\r' in token or '\n' in token:
        print('Invalid or empty token', file=sys.stderr)
        return 2
    probe = Probe(args.url, token, args.insecure, max_requests=args.max_requests)
    report = {'tool': 'Morpheus FC/storage evidence probe', 'version': VERSION, 'started_at': now(),
              'tls_verified': not args.insecure, 'request_budget': probe.max_requests,
              'entries': probe.entries,
              'notes': ['Only GET requests with the API bearer token; no cookies; redirects not followed.',
                        'Pseudonyms are keyed per run and are consistent only inside this report.',
                        'A missing field or endpoint here is evidence for this appliance, token and time only.',
                        'checked_at is the collection time; provider measurement timestamps appear only where the API returns them.',
                        'Review resource-related values before sharing.']}
    try:
        run(probe, args.server_id, args.cluster_id, args.datastore_id, args.extra_path)
    except KeyboardInterrupt:
        report['interrupted'] = True
    finally:
        report.update(finished_at=now(), requests=probe.calls)
        output = args.output.expanduser()
        write_report(output, report, token)
        print(summary(probe.entries), file=sys.stderr)
        print('Report saved: ' + str(output))
        print('Review the report before sharing. Do not share the token.')
    return 0


if __name__ == '__main__':
    sys.exit(main())
