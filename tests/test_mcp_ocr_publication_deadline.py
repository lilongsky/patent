"""Public stdio controls for the exact publication-directory fsync boundary."""

import asyncio
import hashlib
import json
import os
from pathlib import Path
import signal
import sys
import time

import pytest

from test_mcp_ocr_lifecycle_stdio import ROOT, RPC, call, case_environment, provider, wait_until
from test_mcp_ocr_staging_deadline import _alive


def _identity(path):
    info = path.stat()
    return hashlib.sha256(path.read_bytes()).hexdigest(), info.st_dev, info.st_ino


@pytest.mark.parametrize('stop,replace_inode', [
    ('deadline', False), ('deadline', True), ('cancel', False),
    ('eof', False), ('sigterm', False),
])
def test_public_directory_fsync_is_terminated_and_rolled_back_without_release(tmp_path, stop, replace_inode):
    case, source, env = case_environment(tmp_path)
    started, released, ended, flushed = [case / name for name in (
        'directory-started', 'directory-released', 'directory-ended', 'directory-flushed')]
    target = case / 'candidate.md'
    wrapper = tmp_path / 'held_directory_stdio.py'
    wrapper.write_text(
        'import asyncio,importlib.util,os,stat,sys,time\nfrom pathlib import Path\n'
        f'sys.path.insert(0,{str(ROOT / "mcp_servers_mac")!r})\n'
        'original=os.fsync\n'
        'def fsync(fd):\n info=os.fstat(fd)\n'
        f' parent=Path({str(case)!r}).stat()\n'
        ' publication=stat.S_ISDIR(info.st_mode) and (info.st_dev,info.st_ino)==(parent.st_dev,parent.st_ino)\n'
        f' if publication and not Path({str(started)!r}).exists():\n'
        f'  Path({str(started)!r}).write_text(str(os.getpid()))\n'
        f'  while not Path({str(released)!r}).exists(): time.sleep(.01)\n'
        f'  Path({str(ended)!r}).write_text("directory writer survived")\n'
        ' result=original(fd)\n'
        f' if publication: Path({str(flushed)!r}).write_text(str(os.getpid()))\n'
        ' return result\n'
        'os.fsync=fsync\n'
        f'spec=importlib.util.spec_from_file_location("ocr",{str(ROOT / "mcp_servers_mac/deepseek_ocr_lmstudio/main.py")!r});m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m)\n'
        'asyncio.run(m._main())\n')
    before = {str(path): _identity(path) for path in (source, case / 'workflow_state.json')}
    with provider() as (endpoint, model, _, _, _):
        env['LMSTUDIO_OCR_BASE_URL'] = endpoint + '/v1'
        env['LMSTUDIO_OCR_DOCUMENT_TIMEOUT'] = '.7' if stop == 'deadline' else '5'
        client = RPC([sys.executable, str(wrapper)], env)
        response = None
        catalog_seconds = None
        positive = None
        try:
            began = time.monotonic()
            call(client, source, target, case)
            wait_until(started.exists)
            entered_seconds = time.monotonic() - began
            writer_pid = int(started.read_text())
            assert writer_pid != client.process.pid and _alive(writer_pid)
            assert target.read_text() == 'PUBLIC OCR PAGE'
            assert len(list(case.glob('.deepseek-ocr-*.tmp'))) == 1
            linked_identity = _identity(target)
            preserved = None
            if replace_inode:
                target.unlink()
                target.write_text('OTHER INODE')
                preserved = _identity(target)
                assert preserved[1:] != linked_identity[1:]
            stopping = time.monotonic()
            if stop == 'eof':
                client.process.stdin.close()
                client.process.wait(timeout=1.3)
            elif stop == 'sigterm':
                client.process.send_signal(signal.SIGTERM)
                client.process.wait(timeout=1.3)
            else:
                if stop == 'cancel':
                    client.send({'method': 'notifications/cancelled', 'params': {'requestId': 2}})
                catalog_start = time.monotonic()
                client.send({'id': 3, 'method': 'tools/list'})
                catalog = client.receive(1)
                catalog_seconds = time.monotonic() - catalog_start
                assert catalog['id'] == 3 and catalog['result']['tools']
                assert catalog_seconds < .5
                if stop == 'deadline':
                    response = client.receive(1.3)
                    assert response['id'] == 2 and response['result']['isError']
                    assert time.monotonic() - began < 1.3
                else:
                    wait_until(lambda: not _alive(writer_pid))
                    assert client.receive(.1) is None
            terminal_seconds = time.monotonic() - began
            stop_seconds = time.monotonic() - stopping
            assert not _alive(writer_pid)
            assert not released.exists() and not ended.exists() and not flushed.exists()
            assert not list(case.glob('.deepseek-ocr-*.tmp'))
            if preserved:
                assert _identity(target) == preserved
            else:
                assert not target.exists()
            assert {path: _identity(Path(path)) for path in before} == before
            assert model['loads'] == model['unloads'] == 1 and not model['loaded']
            model_at_stop = json.loads(json.dumps(model))
            released.write_text('1')
            time.sleep(.05)
            assert not ended.exists() and not flushed.exists()
            if stop not in ('eof', 'sigterm'):
                call(client, source, case / 'normal.md', case, request_id=4)
                positive = client.receive(2)
                assert positive['id'] == 4 and not positive['result'].get('isError')
                assert (case / 'normal.md').read_text() == 'PUBLIC OCR PAGE'
                assert flushed.exists() and int(flushed.read_text()) != client.process.pid
                assert not _alive(int(flushed.read_text()))
                assert model['loads'] == model['unloads'] == 2 and not model['loaded']
            (tmp_path / 'publication-receipt.json').write_text(json.dumps({
                'stop': stop, 'replace_inode': replace_inode, 'case': str(case),
                'configured_budget_seconds': float(env['LMSTUDIO_OCR_DOCUMENT_TIMEOUT']),
                'directory_fsync_entered_seconds': entered_seconds, 'terminal_seconds': terminal_seconds,
                'stop_seconds': stop_seconds, 'catalog_seconds': catalog_seconds,
                'server_pid': client.process.pid, 'publication_pid': writer_pid,
                'publication_process_reaped_without_release': not _alive(writer_pid),
                'candidate_rollback_or_replacement_identity_preserved': True,
                'private_temporaries': len(list(case.glob('.deepseek-ocr-*.tmp'))),
                'source_state_identity_unchanged': before, 'model_at_stop': model_at_stop,
                'model_after_followup': model, 'response': response, 'normal_followup': positive,
                'normal_followup_directory_fsync_returned_before_success': positive is not None,
            }, indent=2) + '\n')
        finally:
            released.write_text('1')
            client.close()


@pytest.mark.parametrize('failure', ['deadline', 'cancel'])
@pytest.mark.parametrize('replace_inode', [False, True])
def test_parent_gate_after_child_flush_rolls_back_only_frozen_inode(tmp_path, monkeypatch, failure, replace_inode):
    import mcp_ocr_lifecycle as lifecycle
    from mcp_workspace import stage_text
    output = tmp_path / 'candidate.md'
    staged = stage_text(output, 'OWNED CONTENT')
    original_identity = staged.private_identity()
    replacement_identity = None

    async def finish_then_fail(operation, *, deadline):
        nonlocal replacement_identity
        operation()
        assert staged.private_identity() == original_identity
        if replace_inode:
            output.unlink()
            output.write_text('OTHER INODE')
            replacement_identity = _identity(output)
        # Exercise parent rollback using its frozen inode even if the private
        # pathname no longer points to that inode after child completion.
        private = output.parent / staged.temporary_name
        replacement_private = private.with_name(private.name + '.replacement')
        replacement_private.write_text('DIFFERENT PRIVATE INODE')
        os.replace(replacement_private, private)
        assert staged.private_identity() != original_identity
        if failure == 'cancel':
            raise asyncio.CancelledError()
        raise TimeoutError('parent deadline expired after child flush')

    monkeypatch.setattr(lifecycle, '_run_text_process', finish_then_fail)
    exception = asyncio.CancelledError if failure == 'cancel' else TimeoutError
    try:
        with pytest.raises(exception):
            asyncio.run(lifecycle.publish_staged_text_process(staged, deadline=lifecycle.RequestDeadline(5)))
        if replace_inode:
            assert _identity(output) == replacement_identity
        else:
            assert not output.exists()
    finally:
        staged.close()
    assert not list(tmp_path.glob('.mcp-*.tmp'))
