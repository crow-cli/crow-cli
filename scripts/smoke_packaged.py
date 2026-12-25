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
            if mode in ('acp', 'acp2'):
                args += ['--config-dir', str(config)]
            proc = await asyncio.create_subprocess_exec(*args, cwd=directory, env=env, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE)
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
                proc.stdin.close()
                try:
                    await asyncio.wait_for(proc.wait(), 10)
                except asyncio.TimeoutError:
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
            result = await send(request(4, 'tools/call', {'name': 'execute', 'arguments': {'code': 'import sys; print(sys.executable)', 'reset': True, 'python_path': sys.executable, 'timeout': 30}}))
            payload = json.loads(result['structuredContent']['result'])
            assert payload['exit_code'] == 0 and Path(payload['output'].strip()).resolve() == Path(sys.executable).resolve(), payload

        async def acp(send, version):
            info = {'name': 'smoke', 'version': '1'}
            params = {'protocolVersion': version, 'info': info} if version == 2 else {'protocolVersion': 1, 'clientCapabilities': {}, 'clientInfo': info}
            await send(request(1, 'initialize', params))
            result = await send(request(2, 'session/new', {'cwd': directory, 'mcpServers': []}))
            assert result['sessionId'], result

        await run('mcp', mcp)
        subprocess.run([sys.executable, '-m', 'ipykernel', 'install', '--user'], env=env, check=True)
        await run('mcp', mcp)
        await run('acp', lambda send: acp(send, 1))
        await run('acp2', lambda send: acp(send, 2))


asyncio.run(main())
