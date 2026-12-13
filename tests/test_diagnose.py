import io
import json
import os
import runpy
from tempfile import TemporaryDirectory
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from tasks.moeshare import task


class Diagnostics(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = patch.dict(os.environ, DATA_DIR=tmp.name, TASKS_DIR=tmp.name)
        env.start()
        self.addCleanup(env.stop)
        self.app = runpy.run_path(str(Path(__file__).resolve().parents[1] / 'platform/app.py'))
        self.app['atomic_write_json'](os.path.join(tmp.name, 'moeshare', 'config.json'),
                                      {'settings': {'cookie': 'abc_winduser=private', 'proxy': 'http://nas:7890'}})
        self.plugin = self.app['Task']('moeshare', task)
        self.app['TASKS']['moeshare'] = self.plugin

    def test_state(self):
        state = self.app['build_state']()['tasks'][0]
        self.assertTrue(state['can_diagnose'])
        self.assertEqual(state['settings'], {'cookie': ''})
        self.assertTrue(state['use_proxy'])
        self.assertEqual(self.app['global_proxy'](), 'http://nas:7890')

    def login_request(self, step, body):
        handler = self.app['Handler'].__new__(self.app['Handler'])
        handler.path = '/api/login/moeshare/' + step
        data = json.dumps(dict(body, use_proxy=False)).encode()
        handler.rfile = io.BytesIO(data)
        handler.headers = self.app['Handler'].MessageClass()
        handler.headers['Content-Type'] = 'application/json'
        handler.headers['Content-Length'] = str(len(data))
        handler._send_json = Mock()
        handler.do_POST()
        return handler._send_json.call_args.args

    def test_manual_login(self):
        def response(content):
            return Mock(status_code=200, content=content, headers={'Content-Type':'image/png'})
        form = response(b'''<form action="login.php?" method="post" name="login">
            <input name="step" value="2"><input name="qkey" value="-1">
            <img src="ckquestion.php?q=-1&t=1"></form>''')
        home = response(b'''<script>var winduid='42';</script><button id="punch">go</button>''')
        def submit(session, url, **kw):
            self.assertEqual(kw['data']['qkey'], '-1')
            session.cookies.set('winduser','newsession',domain='moeshare.cc',secure=True)
            return response(b'')
        with patch.object(task.requests.Session,'get',side_effect=[form,response(b'png'),home,home]), \
             patch.object(task.requests.Session,'post',autospec=True,side_effect=submit) as post:
            status, result = self.login_request('begin', {})
            self.assertEqual(status, 200, result)
            body = dict(token=result['token'],pwuser='example',pwpwd='privatepw',lgt='2',question='1',answer='privateanswer',qanswer='reply')
            status, result = self.login_request('finish', body)
            self.assertEqual(status, 200, result)
            self.assertNotIn('newsession', str(result))
            self.assertEqual(self.login_request('finish', body)[0], 400)
            post.assert_called_once()
        stored = json.loads(Path(self.plugin.config_path).read_text(encoding='utf-8'))
        self.assertEqual(stored['settings'], {'cookie':'winduser=newsession'})
        self.assertNotIn('private', str(stored))
        self.assertFalse(stored['use_proxy'])

    def test_login_denied(self):
        original = self.plugin.get_config()
        with patch.object(task.requests.Session,'get',return_value=Mock(status_code=403,headers={'cf-mitigated':'challenge'})):
            status, result = self.login_request('begin', {})
            self.assertEqual(status,400)
            self.assertIn('访问验证',result['message'])
            self.assertEqual(original, self.plugin.get_config())

    def test_global_proxy(self):
        runtime = self.app['runtime_config']
        save = self.app['save_proxy']
        self.assertFalse(save('http://bad:99999')[0])
        self.assertTrue(save('http://changed:1234')[0])
        self.assertEqual(runtime(self.plugin, self.plugin.get_config())['settings']['proxy'], 'http://changed:1234')
        self.assertTrue(save('')[0])
        with self.assertRaises(ValueError):
            runtime(self.plugin, self.plugin.get_config())
        self.app['update_config'](self.plugin, {'use_proxy':False})
        restored = self.app['Task']('moeshare', task).get_config()
        self.assertEqual(runtime(self.plugin, restored)['settings']['proxy'], 'direct')
        self.assertNotIn('proxy', restored['settings'])
        self.assertEqual(restored['settings']['cookie'], 'abc_winduser=private')

    def test_preview(self):
        handler = self.app['Handler'].__new__(self.app['Handler'])
        handler.path = '/api/diagnose/moeshare'
        data = b'{"settings":{"cookie":""},"use_proxy":false}'
        handler.rfile = io.BytesIO(data)
        handler.headers = self.app['Handler'].MessageClass()
        handler.headers['Content-Type'] = 'application/json'
        handler.headers['Content-Length'] = str(len(data))
        handler._send_json = Mock()
        original = self.plugin.get_config()
        response = Mock(status_code=200, headers={}, content=b'<script>var winduid="42";var verifyhash="abc";</script><button id="punch">Go</button>')
        with patch.object(task.requests.Session, 'send', return_value=response) as send:
            handler.do_POST()
            send.assert_called_once()
            request = send.call_args.args[0]
            self.assertEqual((request.method, request.url), ('GET', task.HOME))
            self.assertEqual(request.headers['Cookie'], 'abc_winduser=private')
            self.assertFalse(send.call_args.kwargs['proxies'])
        status, result = handler._send_json.call_args.args
        self.assertEqual(status, 200)
        self.assertTrue(result['ok'], result)
        self.assertNotIn('private', json.dumps(result))
        self.assertEqual(original, self.plugin.get_config())
        self.assertFalse(self.plugin.actions)

    def test_challenge_and_proxy_failure(self):
        with patch.object(task.requests.Session, 'send') as send:
            send.return_value = Mock(status_code=403, headers={'cf-mitigated':'challenge'}, content=b'')
            result = task.diagnose(self.plugin.config)
            self.assertIn('访问验证', result['detail'])
            send.side_effect = task.requests.exceptions.ProxyError('private')
            result = task.diagnose(self.plugin.config)
            self.assertIn('代理连接失败', result['detail'])
            self.assertNotIn('private', result['detail'])

    def test_save_then_run(self):
        self.plugin.config['enabled'] = False
        self.plugin.push_action('config')
        self.plugin.push_action('run')
        def stop(*args, **kwargs):
            self.plugin.retired = True
        worker = self.app['task_worker']
        run = Mock(side_effect=stop)
        with patch.dict(worker.__globals__, run_with_retries=run, log=Mock()):
            worker(self.plugin)
        run.assert_called_once_with(self.plugin, self.plugin.config, manual=True)
