"""Actual public stdio private-writer controls with a local synthetic provider."""

import hashlib
import json
import os
from pathlib import Path
import sys
import time

import pytest

from test_mcp_ocr_lifecycle_stdio import ROOT, RPC, call, case_environment, provider, wait_until


def _alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False


def _hash(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.mark.parametrize('stop,after_write,existing_target', [
    ('deadline', False, False),
    ('deadline', True, False),
    ('deadline', True, True),
    ('cancel', True, False),
    ('eof', True, False),
])
def test_public_staging_writer_is_reaped_without_manual_release(tmp_path, stop, after_write, existing_target):
    case, source, env = case_environment(tmp_path)
    target = case / 'candidate.md'
    started, released, ended = [case / name for name in ('stage-started', 'stage-released', 'stage-ended')]
    wrapper = tmp_path / 'held_stage_stdio.py'
    wrapper.write_text(
        'import asyncio,importlib.util,os,sys,time\nfrom pathlib import Path\n'
        f'sys.path.insert(0,{str(ROOT / "mcp_servers_mac")!r})\n'
        'import mcp_ocr_lifecycle as lifecycle\noriginal=lifecycle.stage_text\n'
        'def stage(*args,**kwargs):\n'
        f' if Path({str(started)!r}).exists(): return original(*args,**kwargs)\n'
        + (' staged=original(*args,**kwargs)\n' if after_write else '')
        + f' Path({str(started)!r}).write_text(str(os.getpid()))\n'
        + f' while not Path({str(released)!r}).exists(): time.sleep(.01)\n'
        + f' Path({str(ended)!r}).write_text("writer survived")\n'
        + (' return staged\n' if after_write else ' return original(*args,**kwargs)\n')
        + 'lifecycle.stage_text=stage\n'
        + f'spec=importlib.util.spec_from_file_location("ocr",{str(ROOT / "mcp_servers_mac/deepseek_ocr_lmstudio/main.py")!r});m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m)\n'
        + 'asyncio.run(m._main())\n')
    before = {str(path): _hash(path) for path in (source, case / 'workflow_state.json')}
    with provider() as (endpoint, model, _, _, _):
        env['LMSTUDIO_OCR_BASE_URL'] = endpoint + '/v1'
        env['LMSTUDIO_OCR_DOCUMENT_TIMEOUT'] = '.7' if stop == 'deadline' else '5'
        client = RPC([sys.executable, str(wrapper)], env)
        response = None
        try:
            began = time.monotonic()
            call(client, source, target, case)
            wait_until(started.exists)
            writer_pid = int(started.read_text())
            assert writer_pid != client.process.pid and _alive(writer_pid)
            assert bool(list(case.glob('.deepseek-ocr-*.tmp'))) == after_write
            assert not target.exists()
            preserved = None
            if existing_target:
                target.write_text('EXISTING TARGET')
                preserved = (_hash(target), target.stat().st_ino)
            if stop == 'eof':
                client.process.stdin.close()
                client.process.wait(timeout=1.3)
            else:
                if stop == 'cancel':
                    client.send({'method': 'notifications/cancelled', 'params': {'requestId': 2}})
                catalog_start = time.monotonic()
                client.send({'id': 3, 'method': 'tools/list'})
                catalog = client.receive(1)
                assert catalog['id'] == 3 and catalog['result']['tools']
                assert time.monotonic() - catalog_start < .5
                if stop == 'deadline':
                    response = client.receive(1.3)
                    assert response['id'] == 2 and response['result']['isError']
                    assert time.monotonic() - began < 1.3
                else:
                    wait_until(lambda: not _alive(writer_pid))
                    assert client.receive(.1) is None
            assert not _alive(writer_pid), 'writer must exit before reporting cleanup complete'
            assert not released.exists() and not ended.exists()
            assert not list(case.glob('.deepseek-ocr-*.tmp'))
            if preserved:
                assert (_hash(target), target.stat().st_ino) == preserved
            else:
                assert not target.exists()
            assert {path: _hash(Path(path)) for path in before} == before
            assert model['loads'] == model['unloads'] == 1 and not model['loaded']
            released.write_text('1')
            time.sleep(.05)
            assert not ended.exists() and not list(case.glob('.deepseek-ocr-*.tmp'))
            elapsed = time.monotonic() - began
            if stop != 'eof':
                call(client, source, case / 'normal.md', case, request_id=4)
                positive = client.receive(2)
                assert positive['id'] == 4 and not positive['result'].get('isError')
                assert (case / 'normal.md').read_text() == 'PUBLIC OCR PAGE'
                assert model['loads'] == model['unloads'] == 2 and not model['loaded']
            (tmp_path / 'staging-receipt.json').write_text(json.dumps({
                'stop': stop, 'after_private_write': after_write, 'existing_target': existing_target,
                'configured_budget_seconds': float(env['LMSTUDIO_OCR_DOCUMENT_TIMEOUT']),
                'elapsed_seconds': elapsed, 'writer_pid': writer_pid, 'writer_reaped': not _alive(writer_pid),
                'response': response, 'private_temporaries': len(list(case.glob('.deepseek-ocr-*.tmp'))),
                'source_and_state_hashes_unchanged': before,
                'model': model, 'positive_after_stop': stop != 'eof',
            }, indent=2) + '\n')
        finally:
            released.write_text('1')
            client.close()


def test_reserved_and_default_writers_keep_immutable_publication_and_inode_rollback(tmp_path):
    from mcp_workspace import WorkspaceError, atomic_write_text, reserve_staged_text, stage_text
    target = tmp_path / 'candidate.md'
    reservation = reserve_staged_text(target)
    assert not target.exists() and not list(tmp_path.glob('.mcp-*.tmp'))
    staged = stage_text(target, 'RESERVED CONTENT', staged=reservation)
    assert staged is reservation
    try:
        staged.publish()
    finally:
        staged.close()
    original = (_hash(target), target.stat().st_ino)
    with pytest.raises(WorkspaceError, match='already exists'):
        atomic_write_text(target, 'DO NOT REPLACE')
    assert (_hash(target), target.stat().st_ino) == original
    replacement = tmp_path / 'replacement.md'
    def replace_then_expire():
        replacement.unlink()
        replacement.write_text('OTHER INODE')
        raise TimeoutError('expired after link')
    with pytest.raises(TimeoutError):
        atomic_write_text(replacement, 'OWNED CONTENT', after_publish=replace_then_expire)
    assert replacement.read_text() == 'OTHER INODE'
    assert not list(tmp_path.glob('.mcp-*.tmp'))
