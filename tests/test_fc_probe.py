# SPDX-License-Identifier: GPL-2.0-only
# Copyright (c) 2026 Pawel Wladzinski <pawel.wladzinski@vayana.pl>
import contextlib
import importlib.util
import io
import json
from pathlib import Path
import stat
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

SCRIPT = Path(__file__).resolve().parents[1] / 'tools/morpheus_fc_probe.py'
spec = importlib.util.spec_from_file_location('fc_probe', SCRIPT)
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)

# Synthetic, schema-agnostic host detail. Field names are invented for the test
# and do not claim that Morpheus returns them.
HOST = {'server': {
    'id': 12, 'name': 'hvm-prod-a01.corp.example', 'sshPassword': 'SSHSECRET', 'apiKey': 'APISECRET',
    'internalIp': '10.1.2.3', 'maxStorage': 100, 'status': 'provisioned',
    'config': {'quorumToken': 'QUORUMSECRET'},
    'hbaPorts': [
        {'name': 'host3', 'wwpn': '10:00:00:10:9B:AA:BB:01', 'state': 'Online'},
        {'name': 'host4', 'wwpn': '100000109baabb02', 'state': 'Bypassed'},
    ],
    'interfaces': [{'name': 'eth0', 'type': {'code': 'ethernet'}, 'macAddress': 'aa:bb:cc:dd:ee:ff', 'status': 'up'}],
}}


class Response:
    status = 200
    headers = {'Content-Type': 'application/json'}
    def __init__(self, body): self.body = body
    def __enter__(self): return self
    def __exit__(self, *args): pass
    def read(self, limit): return self.body


class Opener:
    def __init__(self, responses): self.responses, self.requests = list(responses), []
    def open(self, request, timeout):
        self.requests.append(request)
        result = self.responses.pop(0) if self.responses else Response(b'{}')
        if isinstance(result, Exception):
            raise result
        return result


def probe(responses, **kwargs):
    opener = Opener(responses)
    return m.Probe('https://morpheus.example.com', 'TOKENVALUE', opener=opener, names=m.Pseudonyms(b'k' * 32), **kwargs), opener


class SanitizeTests(unittest.TestCase):
    def setUp(self):
        self.names = m.Pseudonyms(b'k' * 32)

    def test_secrets_never_exported(self):
        p, _ = probe([Response(json.dumps(HOST).encode())])
        p.probe('host_detail', '/api/servers/12')
        out = json.dumps(p.entries)
        for secret in ('SSHSECRET', 'APISECRET', 'QUORUMSECRET', 'TOKENVALUE'):
            self.assertNotIn(secret, out)
        self.assertIn('server.sshPassword', out)  # Structure only.

    def test_wwpn_pseudonym_is_format_independent_and_keeps_format(self):
        a = self.names.wwn('10:00:00:10:9B:AA:BB:01')
        b = self.names.wwn('100000109baabb01')
        c = self.names.wwn('100000109baabb02')
        self.assertEqual(a['pseudonym'], b['pseudonym'])
        self.assertNotEqual(a['pseudonym'], c['pseudonym'])
        self.assertEqual(a['format'], {'hex_digits': 16, 'separator': ':', 'case': 'upper', 'prefix': None})
        self.assertEqual(b['format']['separator'], 'none')
        self.assertNotIn('9baabb', json.dumps([a, b, c]).lower())

    def test_pseudonyms_differ_between_runs(self):
        self.assertNotEqual(m.Pseudonyms().wwn('100000109baabb01')['pseudonym'],
                            m.Pseudonyms().wwn('100000109baabb01')['pseudonym'])

    def test_naa_wwid_and_identity_values_hidden(self):
        self.assertTrue(m.sanitize_scalar('wwid', '3600508b1001c' + '0' * 19, self.names)['pseudonym'].startswith('wwn:'))
        self.assertTrue(m.sanitize_scalar('name', 'hvm-prod-a01.corp.example', self.names).startswith('id:'))
        self.assertTrue(m.sanitize_scalar('macAddress', 'AA-BB-CC-DD-EE-FF', self.names).startswith('mac:'))
        self.assertNotIn('10.1.2.3', m.sanitize_scalar('message', 'path to 10.1.2.3 failed', self.names))
        self.assertTrue(m.sanitize_scalar('target', 'fe80::1', self.names).startswith('ip:'))

    def test_state_words_device_names_and_numbers_kept(self):
        self.assertEqual(m.sanitize_scalar('state', 'Bypassed', self.names), 'Bypassed')
        self.assertEqual(m.sanitize_scalar('name', 'host3', self.names), 'host3')
        self.assertEqual(m.sanitize_scalar('lun', '3:0:0:1', self.names), '3:0:0:1')
        self.assertEqual(m.sanitize_scalar('activePaths', 0, self.names), 0)
        self.assertIsNone(m.sanitize_scalar('failedPaths', None, self.names))

    def test_fc_rows_reported_with_bypass_location(self):
        p, _ = probe([Response(json.dumps(HOST).encode())])
        p.probe('host_detail', '/api/servers/12')
        entry = p.entries[0]
        self.assertEqual(entry['bypass_value_paths'], ['server.hbaPorts[].state'])
        rows = [e for e in entry['storage_evidence'] if e['path'].startswith('server.hbaPorts[')]
        self.assertEqual([r['values']['state'] for r in rows], ['Online', 'Bypassed'])
        self.assertEqual(rows[0]['values']['name'], 'host3')
        paths = {s['path'] for s in entry['schema']}
        self.assertIn('server.hbaPorts[].wwpn', paths)
        self.assertIn('server.interfaces[].type.code', paths)

    def test_unrelated_ethernet_interface_not_exported(self):
        p, _ = probe([Response(json.dumps(HOST).encode())])
        p.probe('host_detail', '/api/servers/12')
        self.assertFalse([e for e in p.entries[0]['storage_evidence'] if e['path'].startswith('server.interfaces')])


class RequestTests(unittest.TestCase):
    def test_only_get_with_bearer_and_no_cookie(self):
        p, opener = probe([Response(b'{"server":{}}')] * 10)
        m.run(p, [12], [3], [7], ['/api/example/12'])
        self.assertTrue(opener.requests)
        for request in opener.requests:
            self.assertEqual(request.get_method(), 'GET')
            self.assertEqual(request.get_header('Authorization'), 'Bearer TOKENVALUE')
            self.assertIsNone(request.get_header('Cookie'))
            self.assertTrue(request.full_url.startswith('https://morpheus.example.com/'))

    def test_request_budget_enforced(self):
        p, opener = probe([Response(b'{}')] * 100, max_requests=3)
        m.run(p, [1, 2, 3], [], [], [])
        self.assertEqual(len(opener.requests), 3)
        self.assertEqual(p.entries[-1]['status'], 'skipped')
        self.assertEqual(m.Probe('https://x.example', 't', max_requests=500, opener=Opener([])).max_requests, 60)

    def test_non_json_body_not_stored(self):
        p, _ = probe([Response(b'<html>login SECRETPAGE</html>')])
        p.probe('operator_supplied_path', '/servers/12/storage')
        entry = p.entries[0]
        self.assertEqual(entry['status'], 'not_json')
        self.assertNotIn('SECRETPAGE', json.dumps(entry))

    def test_redirect_reported_not_followed(self):
        error = HTTPError('https://morpheus.example.com/x', 302, 'Found', {'Location': 'https://morpheus.example.com/login/auth?x=1'}, None)
        p, _ = probe([error])
        p.probe('operator_supplied_path', '/infrastructure/servers/12')
        self.assertEqual(p.entries[0]['http'], 302)
        self.assertEqual(p.entries[0]['redirect_path'], '/login/auth')

    def test_http_denied_is_not_empty_success(self):
        p, _ = probe([HTTPError('u', 403, 'Forbidden', {}, None)])
        self.assertIsNone(p.probe('host_devices', '/api/servers/12/devices'))
        self.assertEqual(p.entries[0]['status'], 'http_error')
        self.assertNotIn('storage_evidence', p.entries[0])


class ArgumentTests(unittest.TestCase):
    def parse(self, *extra):
        with contextlib.redirect_stderr(io.StringIO()):
            return m.parse_args(['--url', 'https://morpheus.example.com', '--server-id', '12', *extra])

    def test_extra_path_restricted_to_same_appliance(self):
        for bad in ('https://evil.example/api', '//evil.example/api', 'api/servers', '/api/../x', '/api/x?token=1', '/api/a b'):
            with self.assertRaises(SystemExit, msg=bad):
                self.parse('--extra-path', bad)
        self.assertEqual(self.parse('--extra-path', '/api/servers/12/x?max=10').extra_path, ['/api/servers/12/x?max=10'])

    def test_limits_and_url(self):
        with self.assertRaises(SystemExit):
            self.parse(*sum([['--server-id', str(i)] for i in range(2, 12)], []))
        with self.assertRaises(SystemExit):
            self.parse('--max-requests', '61')
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
            m.parse_args(['--url', 'http://morpheus.example.com', '--server-id', '1'])

    def test_report_private_mode_and_token_redacted(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'sub' / 'report.json'
            m.write_report(path, {'x': 'Bearer TOKENVALUE'}, 'TOKENVALUE')
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            self.assertNotIn('TOKENVALUE', path.read_text())

    def test_main_writes_report_without_token(self):
        with tempfile.TemporaryDirectory() as directory:
            out = Path(directory) / 'r.json'
            responses = [Response(json.dumps(HOST).encode())] + [Response(b'{"devices":[]}')] * 5
            with patch.object(m.getpass, 'getpass', return_value='TOKENVALUE'), \
                 patch.object(m, 'build_opener', return_value=Opener(responses)), \
                 contextlib.redirect_stderr(io.StringIO()), contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(m.main(['--url', 'https://morpheus.example.com', '--server-id', '12', '--output', str(out)]), 0)
            text = out.read_text()
            self.assertNotIn('TOKENVALUE', text)
            report = json.loads(text)
            self.assertEqual(report['requests'], 3)
            self.assertEqual([e['label'] for e in report['entries']], ['host_detail', 'host_devices', 'storage_servers'])


if __name__ == '__main__':
    unittest.main()
