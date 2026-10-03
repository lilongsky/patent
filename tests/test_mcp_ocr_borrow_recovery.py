"""Public stdio recovery uses existing capacity without inventing LOAD ownership."""

import contextlib
import http.server
import json
from pathlib import Path
import threading
import time

import pytest

from test_mcp_ocr_lifecycle_stdio import case_environment, ocr_client, call


@contextlib.contextmanager
def late_load_provider():
    state = {'instances': [], 'loads': 0, 'unloads': [], 'chats': 0,
             'inventory_gets': 0, 'inventory_failure': False}
    accepted, release, finished = (threading.Event() for _ in range(3))

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def reply(self, body, status=200):
            raw = json.dumps(body).encode()
            self.send_response(status)
            self.send_header('Content-Length', str(len(raw)))
            self.end_headers()
            with contextlib.suppress(BrokenPipeError, ConnectionResetError):
                self.wfile.write(raw)

        def do_GET(self):
            if self.path == '/v1/models':
                self.reply({'data': []})
            else:
                state['inventory_gets'] += 1
                if state['inventory_failure']:
                    self.reply({'error': 'inventory unavailable'}, 503)
                else:
                    self.reply({'models': [{'key': 'paddleocr-vl-1.6-mlx',
                                           'loaded_instances': [{'id': item} for item in state['instances']]}]})

        def do_POST(self):
            payload = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            if self.path == '/api/v1/models/load':
                assert payload == {'model': 'paddleocr-vl-1.6-mlx', 'context_length': 16384, 'parallel': 1}
                state['loads'] += 1
                state['instances'] = ['request-owned-late']
                accepted.set()
                assert release.wait(5)
                self.reply({'instance_id': 'request-owned-late'})
                finished.set()
            elif self.path == '/api/v1/models/unload':
                state['unloads'].append(payload['instance_id'])
                self.reply({})
            else:
                state['chats'] += 1
                self.reply({'choices': [{'message': {'content': 'PUBLIC OCR PAGE'}, 'finish_reason': 'stop'}]})

    server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f'http://127.0.0.1:{server.server_port}', state, accepted, release, finished
    finally:
        release.set()
        server.shutdown()
        server.server_close()
        thread.join(2)


def pending_snapshot(env):
    return {p: p.read_bytes() for p in Path(env['TMPDIR']).rglob('submitted-load.json')}


def expire_original(a, source, case, accepted, release):
    started = time.monotonic()
    call(a, source, case / 'expired.md', case)
    assert accepted.wait(5)
    response = a.receive(2)
    assert response['id'] == 2 and response['result']['isError']
    assert time.monotonic() - started < 1.3
    assert not release.is_set() and not (case / 'expired.md').exists()
    a.send({'id': 3, 'method': 'tools/list'})
    assert a.receive()['id'] == 3


@pytest.mark.parametrize('legacy', [False, True])
def test_expired_unknown_load_same_and_distinct_stdio_borrow_then_owner_eof(tmp_path, legacy):
    case, source, env = case_environment(tmp_path)
    frozen = {p: p.read_bytes() for p in (source, case / 'workflow_state.json')}
    with late_load_provider() as (endpoint, state, accepted, release, finished):
        a = ocr_client('lmstudio', endpoint, env, timeout=.7, recovery_timeout=5)
        b = None
        try:
            expire_original(a, source, case, accepted, release)
            journal = pending_snapshot(env)
            assert len(journal) == 1
            path = next(iter(journal))
            if legacy:
                # A prior-version journal has no expires provenance. Capture
                # this fixture's original bytes before all recovery requests.
                record = json.loads(path.read_text())
                record.pop('expires')
                path.write_text(json.dumps(record))
                journal = pending_snapshot(env)
            else:
                assert isinstance(json.loads(path.read_text())['expires'], float)
            release.set()
            assert finished.wait(2)
            state['instances'].append('healthy-external')
            assert a.receive(.1) is None
            call(a, source, case / 'healthy-a.md', case, request_id=4)
            same = a.receive(2)
            assert same['id'] == 4 and not same['result'].get('isError')
            b = ocr_client('lmstudio', endpoint, env, timeout=5)
            call(b, source, case / 'healthy-b.md', case)
            different = b.receive(2)
            assert different['id'] == 2 and not different['result'].get('isError')
            assert (case / 'healthy-a.md').read_text() == (case / 'healthy-b.md').read_text() == 'PUBLIC OCR PAGE'
            assert state['loads'] == 1 and state['unloads'] == [] and state['chats'] == 2
            assert state['inventory_gets'] >= 3 and state['instances'] == ['request-owned-late', 'healthy-external']
            assert pending_snapshot(env) == journal
            assert not list(Path(env['TMPDIR']).rglob('managed.json'))
            assert not list(Path(env['TMPDIR']).rglob('load-response-*.json'))
            assert [json.loads(x) for x in (Path(env['TMPDIR']) / 'request-budgets.jsonl').read_text().splitlines()] == [.7, 5]
            # Loss of all old live leases is not proof an accepted LOAD will
            # never finish. No pending unlink/duplicate LOAD after owner EOF.
            a.process.stdin.close()
            a.process.wait(timeout=3)
            call(b, source, case / 'after-owner-eof.md', case, request_id=4)
            assert not b.receive(2)['result'].get('isError')
            assert state['loads'] == 1 and state['unloads'] == [] and state['chats'] == 3
            assert pending_snapshot(env) == journal and frozen == {p: p.read_bytes() for p in frozen}
        finally:
            release.set()
            if b is not None:
                b.close()
            a.close()


@pytest.mark.parametrize('unavailable', ['empty', 'unhealthy'])
def test_unknown_load_empty_or_unhealthy_inventory_fails_without_duplicate_then_recovers(tmp_path, unavailable):
    case, source, env = case_environment(tmp_path)
    with late_load_provider() as (endpoint, state, accepted, release, finished):
        a = ocr_client('lmstudio', endpoint, env, timeout=.7, recovery_timeout=5)
        b = None
        try:
            expire_original(a, source, case, accepted, release)
            journal = pending_snapshot(env)
            release.set()
            assert finished.wait(2)
            state['instances'] = [] if unavailable == 'empty' else ['request-owned-late']
            state['inventory_failure'] = unavailable == 'unhealthy'
            b = ocr_client('lmstudio', endpoint, env, timeout=5)
            for client, request_id, name in ((a, 4, 'missing-a.md'), (b, 2, 'missing-b.md')):
                started = time.monotonic()
                call(client, source, case / name, case, request_id=request_id)
                response = client.receive(2)
                assert response['id'] == request_id and response['result']['isError']
                assert time.monotonic() - started < 1.3 and not (case / name).exists()
            assert state['loads'] == 1 and state['unloads'] == [] and state['chats'] == 0
            assert state['inventory_gets'] >= 3 and pending_snapshot(env) == journal
            state['inventory_failure'] = False
            state['instances'] = ['request-owned-late', 'healthy-external']
            call(a, source, case / 'recovered-a.md', case, request_id=6)
            assert not a.receive(2)['result'].get('isError')
            call(b, source, case / 'recovered-b.md', case, request_id=4)
            assert not b.receive(2)['result'].get('isError')
            assert state['loads'] == 1 and state['unloads'] == [] and state['chats'] == 2
            assert pending_snapshot(env) == journal
        finally:
            release.set()
            if b is not None:
                b.close()
            a.close()
