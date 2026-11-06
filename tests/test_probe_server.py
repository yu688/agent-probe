import asyncio
import base64
import hashlib
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'host'))
from test_device_service import make_service
try:
    from aiohttp.test_utils import TestClient, TestServer
    from probe_server import create_app, load_token
    from probe_remote import RemoteClient
except ImportError:
    TestClient = None


@unittest.skipIf(TestClient is None, '安装服务依赖后执行 HTTP/WebSocket 测试')
class ServerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.service, self.transports = make_service()
        self.token = 'test-' + 'x' * 40
        self.headers = {'Authorization': f'Bearer {self.token}'}
        self.client = TestClient(TestServer(create_app(self.service, self.token)))
        try:
            await self.client.start_server()
        except BaseException:
            self.service.close()
            await self.client.close()
            raise

    async def asyncTearDown(self):
        await self.client.close()
        self.service.close()

    async def post(self, path, data):
        return await self.client.post('/v1' + path, json=data, headers=self.headers)

    async def get(self, path):
        return await self.client.get('/v1' + path, headers=self.headers)

    async def connect_device(self):
        response = await self.post('/device/connect', {'device': 0})
        self.assertEqual(response.status, 200, await response.text())

    async def wait_complete(self, job_id):
        for _ in range(100):
            response = await self.get('/captures/' + job_id)
            job = await response.json()
            if job['state'] not in ('capturing', 'downloading'):
                return job
            await asyncio.sleep(0.01)
        self.fail('capture timeout')

    async def event(self, ws, kind):
        for _ in range(100):
            event = await ws.receive_json(timeout=2)
            if event['type'] == kind:
                return event
        self.fail('missing event ' + kind)

    async def test_auth_and_parameter_validation(self):
        response = await self.client.get('/v1/health')
        self.assertEqual(response.status, 401)
        self.assertEqual((await self.get('/health')).status, 200)
        self.assertEqual((await self.post('/device/connect', {'device': 9})).status, 404)
        self.assertEqual((await self.post('/captures', {'samples': 9})).status, 400)
        self.assertEqual((await self.post('/captures', {'rate': True})).status, 400)
        self.assertEqual((await self.post('/captures', {'unknown': 3})).status, 400)
        self.assertEqual((await self.post('/device/connect', [])).status, 400)
        self.assertEqual((await self.get('/captures/missing')).status, 404)
        self.assertEqual((await self.post('/captures', {'samples': 8})).status, 409)

    async def test_busy_cancel_download_and_cached_result(self):
        await self.connect_device()
        self.transports[0].hold.set()
        response = await self.post('/captures', {'rate': 2000, 'samples': 262144})
        self.assertEqual(response.status, 202)
        first = (await response.json())['job_id']
        self.assertEqual((await self.post('/captures', {})).status, 409)
        self.assertEqual((await self.get('/captures/' + first + '/data')).status, 409)
        cancelled = await self.post('/captures/' + first + '/cancel', {})
        self.assertEqual((await cancelled.json())['state'], 'cancelled')
        self.transports[0].hold.clear()
        response = await self.post('/captures', {'rate': 1000000, 'samples': 4096})
        job_id = (await response.json())['job_id']
        self.assertEqual((await self.wait_complete(job_id))['state'], 'completed')
        response = await self.get('/captures/' + job_id + '/data')
        original = await response.read()
        metadata = await (await self.get('/captures/' + job_id + '/metadata')).json()
        self.assertEqual(len(original), 2048)
        self.assertEqual(hashlib.sha256(original).hexdigest(), metadata['sha256'])
        self.assertEqual(response.headers['X-Content-SHA256'], metadata['sha256'])
        second = await (await self.post('/captures', {'samples': 8})).json()
        await self.wait_complete(second['job_id'])
        self.assertEqual(await (await self.get('/captures/' + job_id + '/data')).read(), original)
        self.assertEqual(len(await (await self.get('/captures')).json()), 3)

    async def test_websocket_binary_broadcast_replay_and_channel_filter(self):
        await self.connect_device()
        a = await self.client.ws_connect('/v1/events?channel=0', headers=self.headers)
        b = await self.client.ws_connect('/v1/events', headers=self.headers)
        hello = await self.event(a, 'hello')
        await self.event(b, 'hello')
        self.transports[0].events.put((0, b'\xff\x00hello'))
        one, two = await self.event(a, 'uart'), await self.event(b, 'uart')
        self.assertEqual(one, two)
        self.assertEqual(base64.b64decode(one['data_base64']), b'\xff\x00hello')
        await a.close()
        self.transports[0].events.put((0, b'after reconnect'))
        next_event = await self.event(b, 'uart')
        self.assertEqual(next_event['byte_offset'], 7)
        a = await self.client.ws_connect(f"/v1/events?after={one['event_id']}&service_id={hello['service_id']}",
                                         headers=self.headers)
        await self.event(a, 'hello')
        replay = await self.event(a, 'uart')
        self.assertEqual(replay, next_event)
        self.transports[0].events.put((1, b'channel-one'))
        self.assertEqual((await self.event(b, 'uart'))['channel'], 1)
        await a.close()
        await b.close()

    async def test_disconnect_retains_results_and_reports_state(self):
        await self.connect_device()
        response = await self.post('/captures', {'samples': 8})
        job_id = (await response.json())['job_id']
        await self.wait_complete(job_id)
        response = await self.post('/device/disconnect', {})
        self.assertFalse((await response.json())['connected'])
        self.assertEqual((await self.get('/captures/' + job_id + '/data')).status, 200)
        self.assertTrue(self.transports[0].closed)

    async def test_token_is_persistent_and_not_in_api_response(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'token'
            token = load_token(path)
            self.assertGreaterEqual(len(token), 32)
            self.assertEqual(load_token(path), token)
        self.assertNotIn(self.token, await (await self.get('/health')).text())

    async def test_remote_tool_downloads_and_verifies_capture(self):
        await self.connect_device()
        remote = RemoteClient(str(self.client.make_url('')).rstrip('/'), self.token)
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / 'capture.bin'
            job = await asyncio.to_thread(remote.capture, 1000000, 4096, output)
            self.assertEqual(job['state'], 'completed')
            self.assertEqual(len(output.read_bytes()), 2048)
            self.assertTrue(Path(str(output) + '.json').exists())

    async def test_remote_tool_saves_binary_uart_and_gap_metadata(self):
        await self.connect_device()
        remote = RemoteClient(str(self.client.make_url('')).rstrip('/'), self.token)
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / 'uart.bin'
            task = asyncio.create_task(remote.log(0.3, output))
            for _ in range(100):
                if self.service.bus.subscribers:
                    break
                await asyncio.sleep(0.005)
            self.transports[0].events.put((0, b'\x00\xffagent'))
            self.service.bus.publish('gap', reason='test-gap')
            summary = await task
            self.assertEqual(output.read_bytes(), b'\x00\xffagent')
            self.assertEqual(summary['gap_events'], 1)
            self.assertIn('file_offset', Path(str(output) + '.jsonl').read_text())


if __name__ == '__main__':
    unittest.main()
