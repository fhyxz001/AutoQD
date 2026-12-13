import os
import unittest
from datetime import date
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from tasks.moeshare import task


def page(body):
    return Mock(status_code=200, content=("<script>var winduid='42';</script>" + body).encode())


class ProxySettings(unittest.TestCase):
    def test_route(self):
        env = 'http://env.invalid:8080'
        explicit = 'http://user:pass@proxy.invalid:7890'
        with patch.dict(os.environ, {'HTTPS_PROXY': env}, clear=True):
            for value, expected in [('', env), ('env', env), ('direct', None), (explicit, explicit),
                                    ('https://proxy.invalid:3128', 'https://proxy.invalid:3128')]:
                with self.subTest(value=value), task.requests.Session() as session:
                    task._configure_proxy(session, value)
                    with patch.object(session, 'send') as send:
                        for url in (task.HOME, task.PUNCH, task.SHOP, task.PAY, task.BOX):
                            session.get(url)
                            self.assertEqual(send.call_args.kwargs['proxies'].get('https'), expected)

    def test_invalid_proxy(self):
        for proxy in ['host:7890', 'http://host:65536', 'http://mysecret@[bad:80', 'http://host:80/path']:
            with patch.object(task.requests.Session, 'send') as send:
                result = task.run({'settings': {'cookie': 'test=1', 'proxy': proxy}})
                send.assert_not_called()
                self.assertFalse(result['ok'])
                self.assertNotIn('mysecret', result['detail'])

    def test_failure_does_not_leak_or_retry(self):
        with patch.object(task.requests.Session, 'send', side_effect=task.requests.exceptions.ProxyError('mysecret')) as send:
            result = task.run({'settings': {'cookie': 'test=1', 'proxy': 'http://u:mysecret@localhost:7890'}})
            send.assert_called_once()
            self.assertIn('代理连接失败', result['detail'])
            self.assertNotIn('mysecret', result['detail'])


class LoginState(unittest.TestCase):
    def check_home(self, html, status=200):
        session = Mock()
        session.get.return_value = Mock(status_code=status, headers={}, content=html.encode())
        return task._home(session)

    def test_logged_in(self):
        button = '<button class="card card_old" disabled>每日打卡</button>'
        for script in ["var winduid = '42';", 'window.winduid=42;', 'let winduid="42";']:
            self.assertEqual(self.check_home(f'<script>{script}</script>'+button).uid, 42)
        links = '<a class="fr appMenu" href="u/42">我的空间</a><a href="login.php?action=quit&verify=x">退出</a>'
        self.assertEqual(self.check_home(links+button).uid, 42)
        with self.assertRaisesRegex(ValueError, '不一致'):
            self.check_home('<script>var winduid=7;</script>'+links+button)

    def test_diagnostics(self):
        for html, status, expected in [('<title>Just a moment...</title>', 200, '访问验证'),
                                       ('<title>Just a moment...</title>', 403, '访问验证'),
                                       ('<script>var winduid=0;</script>', 200, '游客'),
                                       ('<div class="tip-content">请先登录</div>', 200, '登录页'),
                                       ('<div class="tip-content">提示</div>', 200, '站点提示页'),
                                       ('<a href="u/42">其他用户</a>', 200, '未知页面')]:
            with self.assertRaisesRegex(ValueError, expected):
                self.check_home(html, status)


def pay(n, mb=12):
    return page(f'<ul class="user-integral s5 cc mb20"><li>MB：{mb}</li><li>本月打卡：{n}</li></ul>'
                '<tr><td>本月打卡+3</td></tr><li>本月打卡：31</li>')


def box(item=35, name='活跃度卡', count=1, uid=42):
    return page(f'''<a>我的道具箱</a>共有&nbsp;<span>{count}</span>&nbsp;个可用道具<div class="toolItem"><tr><th>{name}</th></tr>
        <tr><td>拥有数量 <span>{count}</span> 个</td><td>
        <a class="usetool" href="profile.php?action=toolcenter&job=use&uid={uid}&toolid={item}">使用道具</a>
        <a href="profile.php?action=toolcenter&job=sell&id={item}">转让</a></td></tr></div>''')


def shop(price, item, name):
    return page(f'''<div class="toolItem"><tr><th><a href="profile.php?action=toolcenter&job=buy&id={item}">{name}</a></th></tr>
        <tr><td>价格：</td><td><span>{price}</span> [本月打卡]</td></tr><tr><td>库存：</td><td>8853 个</td><td>购买</td></tr></div>''')


def buy(price, item, name):
    return page(f'''<form action="profile.php?action=toolcenter&" method="post">
        <input type="hidden" name="job" value="buy"><input type="hidden" name="step" value="2">
        <input type="hidden" name="id" value="{item}"><div class="toolItem"><tr><th>{name}</th></tr>
        <tr><th>价格：</th><td><span>{price}</span> 本月打卡</td></tr><tr><th>库存：</th><td>8853</td></tr>
        <tr><td><div><input type="radio" name="buymethod" value="0">积分购买 (单价：<span>{price}</span> 本月打卡)</div></td></tr>
        <tr><td><input name="nums" type="text" value="1"></td></tr><tr><th>本月打卡</th><td>0</td></tr></div></form>''')


def jobs(button='', token='abc'):
    return page(f'''<script>var verifyhash='{token}';</script><h4>任务中心</h4>
        <tr><td>本月打卡补贴</td><td>可获得 本月打卡 3 次</td>
        <td><a class="tasks_{button}" id="{button}_54">操作</a></td></tr>''')


class Subsidy(unittest.TestCase):
    def setUp(self):
        self.session = Mock()
        self.session.post.return_value = page('')

    def test_unavailable_or_other_job(self):
        self.session.get.side_effect = [jobs(), page('任务中心<a class="tasks_apply" id="apply_55">申请</a>')]
        self.assertIn('不可领', task._subsidy(self.session, 42))
        self.session.post.assert_not_called()

    def test_pending(self):
        self.session.get.side_effect = [jobs('gain'), pay(5), pay(8)]
        self.assertIn('+3', task._subsidy(self.session, 42))
        self.session.post.assert_called_once()
        self.assertEqual(self.session.post.call_args.kwargs['params']['action'], 'gain')

    def test_apply_then_gain(self):
        self.session.get.side_effect = [jobs(), jobs('apply'), pay(12), pay(12), jobs('gain','def'), pay(15)]
        self.assertIn('+3', task._subsidy(self.session, 42))
        self.assertEqual([c.kwargs['params'] for c in self.session.post.call_args_list],
                         [dict(action='apply',verify='abc'), dict(action='gain',verify='def')])
        for c in self.session.post.call_args_list:
            self.assertEqual(c.kwargs['data'], {'id':'54','step':'2'})

    def test_month_end_direct_credit(self):
        award = (31,33,'全满勤奖')
        self.session.get.side_effect = [jobs(), jobs('apply'), pay(28), pay(31), shop(*award), pay(31),
                                        buy(*award), box(), pay(0), box(33,'全满勤奖'), page('成功'), pay(0,82), box()]
        with TemporaryDirectory() as tmp, patch.dict(os.environ, DATA_DIR=tmp), patch.object(task, '_today', return_value=date(2026,12,31)):
            result = task._after_punch(self.session, 42, '已打卡')
        self.assertTrue(result['ok'], result)
        self.assertIn('全满勤奖', result['detail'])
        self.assertEqual(self.session.post.call_count, 2)

    def test_unconfirmed(self):
        self.session.get.side_effect = [jobs('gain'), pay(5), pay(5)]
        result = task._after_punch(self.session, 42, '已打卡')
        self.assertFalse(result['ok'])
        self.assertIn('暂缓兑换', result['detail'])

    def test_cooldown(self):
        self.session.get.side_effect = [jobs(), jobs('apply'), pay(12), pay(12), jobs()]
        self.session.post.return_value = page('还需等待 720 小时')
        self.assertIn('不可领', task._subsidy(self.session, 42))


class MonthEnd(unittest.TestCase):
    def execute(self, pages, day=date(2028, 2, 29)):
        session = Mock()
        session.get.side_effect = pages
        session.post.return_value = page('')
        with TemporaryDirectory() as tmp, patch.dict(os.environ, DATA_DIR=tmp), patch.object(task, '_today', return_value=day):
            first = task._finish(session, 42, '已打卡')
            if session.post.called:
                self.assertEqual(first['ok'], task._finish(session, 42, '已打卡')['ok'])
                session.post.assert_called_once()
        return first, session

    def test_tiers(self):
        for n, price, item, name in [(15,15,29,'小半勤奖'), (19,15,29,'小半勤奖'), (20,20,30,'中半勤奖'),
                                    (24,24,31,'大半勤奖'), (29,27,32,'满勤安慰奖'), (30,30,36,'满勤奖'), (34,31,33,'全满勤奖')]:
            with self.subTest(n=n):
                gain = {15:15, 20:25, 24:30, 27:40, 30:60, 31:70}[price]
                result, session = self.execute([shop(price,item,name), pay(n), buy(price,item,name), box(),
                                                pay(n-price), box(item,name), page('提示信息'), pay(n-price,12+gain), box()])
                self.assertTrue(result['ok'], result)
                uses = [c.args[0] for c in session.get.call_args_list if 'job=use&' in c.args[0]]
                self.assertEqual(uses, [f'{task.SHOP}&job=use&uid=42&toolid={item}'])
                self.assertEqual(session.post.call_args.kwargs['data'],
                                 dict(job='buy', step='2', id=str(item), buymethod='0', nums='1'))

    def test_skip(self):
        result, session = self.execute([], date(2028, 2, 28))
        session.get.assert_not_called()
        result, session = self.execute([page(''), pay(5)], date(2026, 12, 31))
        self.assertIn('不足', result['detail'])
        session.post.assert_not_called()

    def test_mismatch(self):
        for form in [buy(16,29,'小半勤奖'), buy(15,30,'小半勤奖')]:
            result, session = self.execute([shop(15,29,'小半勤奖'), pay(15), form])
            self.assertFalse(result['ok'])
            session.post.assert_not_called()

    def test_unconfirmed(self):
        result, session = self.execute([shop(15,29,'小半勤奖'), pay(15), buy(15,29,'小半勤奖'), box(), pay(15)])
        self.assertFalse(result['ok'])
        session.post.assert_called_once()

    def test_no_wrong_or_duplicate_use(self):
        award = (15, 29, '小半勤奖')
        for inventory, uses in [(box(), 0), (box(29,'小半勤奖'), 0), (box(29,'小半勤奖',2,99), 0),
                                (box(29,'小半勤奖',2), 1)]:
            result, session = self.execute([shop(*award), pay(15), buy(*award), box(29,'小半勤奖'),
                                            pay(0), inventory, page('祝贺您获得6个活跃度'), pay(0), box()])
            self.assertFalse(result['ok'])
            self.assertEqual(sum('job=use&' in c.args[0] for c in session.get.call_args_list), uses)

    def test_unchanged_inventory(self):
        award = (15, 29, '小半勤奖')
        result, _ = self.execute([shop(*award), pay(15), buy(*award), box(), pay(0), box(29,'小半勤奖'),
                                  page('失败'), pay(0,27), box(29,'小半勤奖')])
        self.assertFalse(result['ok'])
