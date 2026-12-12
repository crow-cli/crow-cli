"""Exercise MCP execution and ACP session creation in a release binary."""
import asyncio
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile


async def main():
    binary = str(Path(sys.argv[1]).resolve())
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        config = root / 'config'
        config.mkdir()
        (config / 'config.yaml').write_text(json.dumps({
            'providers': {'test': {'api_key': 'test', 'base_url': 'https://example.invalid/v1'}},
            'models': {'test': {'provider': 'test', 'model': 'test'}},
            'mcpServers': {'crow-mcp': {'command': binary, 'args': ['mcp']}},
        }))
        env = dict(os.environ, HOME=directory, USERPROFILE=directory, JUPYTER_DATA_DIR=str(root / 'jupyter'))
        env.pop('JUPYTER_PATH', None)

        async def run(mode, requests):
            args = [binary, mode]
            if mode == 'acp':
                args += ['--config-dir', str(config)]
            proc = await asyncio.create_subprocess_exec(*args, cwd=directory, env=env, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=None)
            async def send(message):
                proc.stdin.write((json.dumps(message) + '\n').encode())
                await proc.stdin.drain()
                if 'id' not in message:
                    return None
                while True:
                    line = await asyncio.wait_for(proc.stdout.readline(), 120)
                    if not line:
                        raise RuntimeError(f'{mode} closed its connection')
                    reply = json.loads(line)
                    if reply.get('id') == message['id']:
                        if 'result' not in reply:
                            raise RuntimeError(reply)
                        return reply['result']
            try:
                await requests(send)
            finally:
                proc.terminate()
                await asyncio.wait_for(proc.wait(), 15)

        def request(id, method, params):
            return {'jsonrpc': '2.0', 'id': id, 'method': method, 'params': params}

        async def mcp(send):
            await send(request(1, 'initialize', {'protocolVersion': '2025-03-26', 'capabilities': {}, 'clientInfo': {'name': 'smoke', 'version': '1'}}))
            await send({'jsonrpc': '2.0', 'method': 'notifications/initialized'})
            tools = await send(request(2, 'tools/list', {}))
            assert any(tool['name'] == 'execute' for tool in tools['tools'])
            result = await send(request(3, 'tools/call', {'name': 'execute', 'arguments': {'code': 'print(2 + 2); print(callable(fs))', 'timeout': 30}}))
            payload = json.loads(result['structuredContent']['result'])
            assert payload['exit_code'] == 0 and payload['output'].strip() == '4\nTrue', payload
            code = """import sys, subprocess, tempfile, pathlib, multiprocessing
from concurrent.futures import ProcessPoolExecutor
import crow_cli.timers as timers
timers.make_app('redis://127.0.0.1:1/0').finalize()
def run(*args):
    return subprocess.run([sys.executable, *args], capture_output=True, text=True)
r = run('-c', 'import sys; print(sys.argv[1:])', 'a')
assert r.returncode == 0 and r.stdout.strip() == "['a']", r
assert run('-m', 'platform').returncode == 0
with tempfile.TemporaryDirectory() as d:
    p = pathlib.Path(d) / 'script.py'
    p.write_text('print(123)')
    r = run(str(p))
    assert r.returncode == 0 and r.stdout.strip() == '123', r
assert run('-c', 'raise SystemExit(3)').returncode == 3
r = run('--version')
assert r.returncode == 0 and 'crow' in r.stdout.lower(), r
for method in ['spawn'] + (['forkserver'] if sys.platform != 'win32' else []):
    with ProcessPoolExecutor(1, mp_context=multiprocessing.get_context(method)) as pool:
        assert pool.submit(pow, 2, 10).result(timeout=30) == 1024
print('interpreter ok')"""
            result = await send(request(5, 'tools/call', {'name': 'execute', 'arguments': {'code': code, 'timeout': 90}}))
            payload = json.loads(result['structuredContent']['result'])
            assert payload['exit_code'] == 0 and 'interpreter ok' in payload['output'], payload
            result = await send(request(4, 'tools/call', {'name': 'execute', 'arguments': {'code': 'import sys; print(sys.executable)', 'reset': True, 'python_path': sys.executable, 'timeout': 30}}))
            payload = json.loads(result['structuredContent']['result'])
            assert payload['exit_code'] == 0 and Path(payload['output'].strip()).resolve() == Path(sys.executable).resolve(), payload

        async def acp(send):
            await send(request(1, 'initialize', {'protocolVersion': 1, 'clientCapabilities': {}, 'clientInfo': {'name': 'smoke', 'version': '1'}}))
            result = await send(request(2, 'session/new', {'cwd': directory, 'mcpServers': []}))
            assert result['sessionId'], result

        await run('mcp', mcp)
        subprocess.run([sys.executable, '-m', 'ipykernel', 'install', '--user'], env=env, check=True)
        await run('mcp', mcp)
        await run('acp', acp)


asyncio.run(main())
