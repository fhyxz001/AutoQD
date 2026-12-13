"""萌享 MoeShare：复用浏览器 Cookie，在个人中心确认每日打卡状态。"""

import base64
import os
import re
import secrets
import threading
import time
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import requests


HOME = 'https://moeshare.cc/u.php'
LOGIN = 'https://moeshare.cc/login.php'
PUNCH = 'https://moeshare.cc/jobcenter.php'
JOB_LIST = PUNCH + '?action=list'
JOB_APPLIED = PUNCH + '?action=applied'
PROFILE = 'https://moeshare.cc/profile.php'
SHOP = PROFILE + '?action=toolcenter'
PAY = 'https://moeshare.cc/userpay.php'
BOX = SHOP + '&job=mytool'
MB_REWARD = {29: 15, 30: 25, 31: 30, 32: 40, 36: 60, 33: 70}
AWARDS = [(31, 33, '全满勤奖'), (30, 36, '满勤奖'), (27, 32, '满勤安慰奖'),
          (24, 31, '大半勤奖'), (20, 30, '中半勤奖'), (15, 29, '小半勤奖')]
SUPPORTS_PROXY = True
SETTINGS = [
    {
        'key': 'cookie', 'label': '手动填写 Cookie（可选）', 'type': 'password',
        'help': '账号登录成功后无需填写。留空沿用已保存会话。',
    },
]


class HomePage(HTMLParser):
    def __init__(self):
        super().__init__()
        self.in_script = False
        self.uid = None
        self.space_uid = None
        self.logout = False
        self.login_form = False
        self.notice = False
        self.login_prompt = False
        self.verify = None
        self.done = None

    def handle_starttag(self, tag, attrs):
        if tag == 'script':
            self.in_script = True
        elif tag == 'a':
            link = dict(attrs)
            href = link.get('href') or ''
            if 'appMenu' in (link.get('class') or '').split():
                space = re.fullmatch(r'(?:https://moeshare\.cc/|/)?u/(\d+)/?', href)
                if space:
                    self.space_uid = int(space[1])
            if href.startswith('login.php?action=quit'):
                self.logout = True
        elif tag == 'form':
            if 'login.php' in (dict(attrs).get('action') or ''):
                self.login_form = True
        elif tag == 'div':
            if 'tip-content' in (dict(attrs).get('class') or '').split():
                self.notice = True
        elif tag == 'button':
            button = dict(attrs)
            classes = (button.get('class') or '').split()
            if 'card_old' in classes and 'disabled' in button:
                self.done = True
            elif 'disabled' not in button and (button.get('id') == 'punch'
                    or 'punchJob(' in (button.get('onclick') or '')):
                self.done = False

    def handle_endtag(self, tag):
        if tag == 'script':
            self.in_script = False

    def handle_data(self, data):
        if not self.in_script:
            if re.search(r'请先登[录陆]|尚未登[录陆]|您还没有登[录陆]|您还不是会员', data):
                self.login_prompt = True
            return
        uid = re.search(r'''(?:^|[;\n])\s*(?:(?:var|let|const)\s+|window\.)?winduid\s*=\s*['"]?(\d+)['"]?\s*(?=;|,|$)''', data)
        verify = re.search(r'''\bvar\s+verifyhash\s*=\s*['"](\w+)['"]''', data)
        if uid:
            self.uid = int(uid[1])
        if verify:
            self.verify = verify[1]


def _check(response):
    if (response.headers.get('cf-mitigated') == 'challenge'
            or re.search(rb'(?i)<title>\s*Just a moment|window\._cf_chl_opt\s*=', response.content)):
        raise ValueError(f'萌享返回访问验证页（HTTP {response.status_code}），请检查部署网络能否正常访问站点')
    if response.status_code != 200:
        raise ValueError(f'萌享返回 HTTP {response.status_code}，请检查登录状态及站点访问限制')


def _parse_page(response, parser):
    _check(response)
    page = parser()
    page.feed(response.content.decode('utf-8', errors='replace'))
    page.close()
    if page.uid is None and page.logout and page.space_uid:
        page.uid = page.space_uid
    if page.uid == 0 or (not page.uid and (page.login_form or page.login_prompt)):
        raise ValueError('萌享返回游客或登录页，请检查 moeshare.cc 的登录状态及 Cookie 是否完整、有效')
    if not page.uid:
        kind = '站点提示页' if page.notice else '未知页面'
        raise ValueError(f'萌享返回{kind}（HTTP 200，{len(response.content)} 字节，未识别用户 ID），请检查部署端访问情况')
    if page.space_uid and page.uid != page.space_uid:
        raise ValueError('萌享页面用户 ID 与我的空间不一致，已停止')
    return page


def _home(session):
    response = session.get(HOME, timeout=20, allow_redirects=False)
    page = _parse_page(response, HomePage)
    if page.done is None:
        raise ValueError('未识别到每日打卡按钮，请检查个人中心页面')
    return page


class MarketPage(HomePage):
    def __init__(self):
        super().__init__()
        self.text = []
        self.items = []
        self.forms = []
        self.form = None
        self.integral_start = None
        self.integrals = []
        self.job_buttons = set()

    def handle_starttag(self, tag, attrs):
        super().handle_starttag(tag, attrs)
        attr = dict(attrs)
        if tag == 'a' and 'disabled' not in attr:
            classes = attr.get('class', '').split()
            if attr.get('id') == 'apply_54' and 'tasks_apply' in classes:
                self.job_buttons.add('apply')
            if attr.get('id') == 'gain_54' and not any(c.endswith('_old') for c in classes):
                self.job_buttons.add('gain')
        if tag == 'ul' and 'user-integral' in attr.get('class', '').split():
            self.integral_start = len(self.text)
        if tag in ('tr', 'p', 'li', 'br', 'div'):
            self.text.append('\n')
        if tag == 'div' and 'toolItem' in attr.get('class', '').split():
            self.items.append((len(self.text), []))
        if tag == 'a' and self.items:
            self.items[-1][1].append(urljoin(SHOP, attr.get('href', '')))
        if tag == 'form' and attr.get('method', '').lower() == 'post':
            self.form = (attr.get('action', ''), [])
            self.forms.append(self.form)
        if self.form and tag in ('input', 'select', 'textarea', 'button') and 'disabled' not in attr:
            self.form[1].append(attr)

    def handle_endtag(self, tag):
        super().handle_endtag(tag)
        if tag == 'ul' and self.integral_start is not None:
            self.integrals.extend(''.join(self.text[self.integral_start:]).splitlines())
            self.integral_start = None
        if tag == 'form':
            self.form = None

    def handle_data(self, data):
        super().handle_data(data)
        if not self.in_script:
            self.text.append(re.sub(r'\s+', '', data))


def _market(session, url, uid):
    response = session.get(url, timeout=20, allow_redirects=False)
    page = _parse_page(response, MarketPage)
    if page.uid != uid:
        raise ValueError('页面登录状态或用户不一致')
    return page


def _balance(rows, currency):
    values = [m[1] for row in rows if (m := re.fullmatch(rf'{currency}[:：](\d+)', row))]
    if len(values) != 1:
        raise ValueError(f'无法从积分页确认「{currency}」余额，请检查 userpay.php')
    return int(values.pop())


def _job_page(session, uid, url):
    page = _market(session, url, uid)
    text = ''.join(page.text)
    if '任务中心' not in text or (page.job_buttons and '本月打卡补贴' not in text):
        raise ValueError('无法确认任务中心的打卡补贴')
    return page


def _job_submit(session, page, action):
    if not page.verify or action not in page.job_buttons:
        raise ValueError('补贴操作不可用，未提交')
    response = session.post(
        PUNCH, params={'action': action, 'verify': page.verify}, data={'id': '54', 'step': '2'},
        headers={'Referer': JOB_LIST if action == 'apply' else JOB_APPLIED,
                 'X-Requested-With': 'XMLHttpRequest'}, timeout=20, allow_redirects=False,
    )
    _check(response)
    return response.content.decode('utf-8', errors='replace')


def _subsidy(session, uid):
    # 720 小时是滚动周期；以站点按钮为准，也能接续上次中断的申请。
    applied = _job_page(session, uid, JOB_APPLIED)
    if 'gain' not in applied.job_buttons:
        available = _job_page(session, uid, JOB_LIST)
        if 'apply' not in available.job_buttons:
            return '补贴暂不可领'
    before = _balance(_market(session, PAY, uid).integrals, '本月打卡')
    if 'gain' not in applied.job_buttons:
        reply = _job_submit(session, available, 'apply')
        balance = _balance(_market(session, PAY, uid).integrals, '本月打卡')
        if balance == before + 3:
            return f'打卡补贴 +3（{before} → {balance}）'
        if balance != before:
            raise ValueError('申请后余额变化异常，请核对积分日志')
        applied = _job_page(session, uid, JOB_APPLIED)
        if 'gain' not in applied.job_buttons:
            if re.search(r'冷却|已领取|已完成|间隔|下次申请|还需等待|后才可|后才能', reply):
                return '补贴暂不可领'
            raise ValueError('补贴未到账且未找到领奖按钮，请检查「我申请的」')
    _job_submit(session, applied, 'gain')
    balance = _balance(_market(session, PAY, uid).integrals, '本月打卡')
    if balance != before + 3:
        raise ValueError('补贴 +3 未确认，请核对积分日志')
    return f'打卡补贴 +3（{before} → {balance}）'


def _owned(session, uid, award):
    _, item_id, name = award
    page = _market(session, BOX, uid)
    if not re.search(r'共有\d+个可用道具', ''.join(page.text)):
        raise ValueError('无法识别道具箱')
    url = f'{SHOP}&job=use&uid={uid}&toolid={item_id}'
    count = None
    for i, (start, links) in enumerate(page.items):
        end = page.items[i+1][0] if i+1 < len(page.items) else len(page.text)
        text = ''.join(page.text[start:end])
        if name not in text.splitlines() and url not in links:
            continue
        quantities = re.findall(r'拥有数量([1-9]\d*)个', text)
        if (count is not None or name not in text.splitlines() or links.count(url) != 1
                or len(quantities) != 1):
            raise ValueError(f'{name}数量或使用链接异常')
        count = int(quantities[0])
    return count or 0, url


def _purchase_form(page, award):
    price, item_id, name = award
    rows = ''.join(page.text).splitlines()
    if (name not in rows or f'价格：{price}本月打卡' not in rows
            or f'积分购买(单价：{price}本月打卡)' not in rows
            or not any(re.fullmatch(r'库存：[1-9]\d*', row) for row in rows)):
        raise ValueError('购买页名称、单价、币种或库存不匹配')
    forms = [inputs for action, inputs in page.forms if action and urljoin(SHOP, action).rstrip('&') == SHOP]
    if len(forms) != 1:
        raise ValueError('未找到唯一的道具购买表单')
    fields = {'job': 'buy', 'step': '2', 'id': str(item_id), 'buymethod': '0', 'nums': '1'}
    actual = [(f['name'], f.get('value')) for f in forms[0] if f.get('name')]
    if sorted(actual, key=lambda pair: pair[0]) != sorted(fields.items()):
        raise ValueError('购买参数已变化，取消兑换')
    return fields


def _today():
    return datetime.now(timezone(timedelta(hours=8))).date()


def _redeem(session, uid, today):
    # 先落盘再提交：即使超时或进程重启，也不能盲目再次扣款。
    root = Path(os.getenv('DATA_DIR', Path(__file__).resolve().parents[2] / 'data'))
    root.mkdir(parents=True, exist_ok=True)
    marker = root / f'moeshare_{uid}_{today:%Y%m}.txt'
    if marker.exists():
        state = marker.read_text(encoding='utf-8')
        if state.startswith('已兑换'):
            return state
        raise ValueError(f'上次购买或使用结果待核实，请核对道具箱及 {marker.name}，不会重复提交')

    shop = _market(session, SHOP, uid)
    balance = _balance(_market(session, PAY, uid).integrals, '本月打卡')
    award = next((a for a in AWARDS if a[0] <= balance), None)
    if not award:
        return f'本月打卡 {balance}，不足 15，跳过兑换'
    price, item_id, name = award
    url = f'{SHOP}&job=buy&id={item_id}'
    for i, (start, links) in enumerate(shop.items):
        if url not in links:
            continue
        end = shop.items[i+1][0] if i+1 < len(shop.items) else len(shop.text)
        item = ''.join(shop.text[start:end])
        if (name in item.splitlines() and f'价格：{price}[本月打卡]' in item.splitlines()
                and re.search(r'库存：[1-9]\d*个', item)):
            break
    else:
        raise ValueError(f'{name}价格、币种或库存异常，未兑换')
    fields = _purchase_form(_market(session, url, uid), award)
    previous, _ = _owned(session, uid, award)
    if _today() != today:
        raise ValueError('日期已变化，取消兑换')
    with marker.open('x', encoding='utf-8') as f:
        f.write(f'待确认：{name}，原余额 {balance}，价格 {price}')
    response = session.post(SHOP + '&', data=fields, headers={'Referer': url}, timeout=20, allow_redirects=False)
    if response.status_code not in (200, 302, 303):
        raise ValueError(f'兑换返回 HTTP {response.status_code}，请核对道具箱')
    rows = _market(session, PAY, uid).integrals
    remaining = _balance(rows, '本月打卡')
    if remaining != balance - price or _today() != today:
        raise ValueError(f'{name}扣款未确认，请核对道具箱，不会重复提交')
    result = f'已兑换{name} × 1，本月打卡 {balance} → {remaining}'
    marker.write_text('使用待确认：' + result, encoding='utf-8')
    before = _balance(rows, 'MB')
    current, use_url = _owned(session, uid, award)
    if current != previous + 1 or _today() != today:
        raise ValueError(f'{result}，未确认当日新增一件，未使用')
    # 使用链接本身会消耗道具，不跟随跳转，不因提示页文案不同而重试。
    response = session.get(use_url, headers={'Referer': BOX}, timeout=20, allow_redirects=False)
    _check(response)
    after = _balance(_market(session, PAY, uid).integrals, 'MB')
    final_count, _ = _owned(session, uid, award)
    if final_count != previous or after - before != MB_REWARD[item_id]:
        raise ValueError(f'{result}，MB 到账未确认，请检查积分日志，不会重复使用')
    result += f'；已使用，MB {before} → {after}（+{after-before}）'
    marker.write_text(result, encoding='utf-8')
    return result


def _finish(session, uid, detail):
    today = _today()
    if (today + timedelta(days=1)).day == 1:
        try:
            detail += '；' + _redeem(session, uid, today)
        except OSError as exc:
            return {'ok': False, 'detail': f'{detail}；月底兑换异常：{type(exc).__name__}，请核对道具箱'}
        except ValueError as exc:
            return {'ok': False, 'detail': f'{detail}；月底兑换：{exc}'}
    return {'ok': True, 'detail': detail}


def _after_punch(session, uid, detail):
    try:
        subsidy = _subsidy(session, uid)
    except (requests.RequestException, ValueError) as exc:
        reason = type(exc).__name__ if isinstance(exc, requests.RequestException) else str(exc)
        return {'ok': False, 'detail': f'{detail}；补贴检查失败：{reason}，暂缓兑换'}
    return _finish(session, uid, f'{detail}；{subsidy}')


def _configure_proxy(session, value):
    proxy = str(value or '').strip()
    if proxy.lower() in ('', 'env'):
        return
    # requests 会用环境变量覆盖 session.proxies；显式指定时禁用环境代理。
    session.trust_env = False
    if proxy.lower() == 'direct':
        return
    try:
        parsed = urlsplit(proxy)
        if (parsed.scheme not in ('http', 'https') or not parsed.hostname or not parsed.port
                or parsed.path not in ('', '/') or parsed.query or parsed.fragment
                or re.search(r'[\s\\\x00-\x1f\x7f]', proxy)):
            raise ValueError
    except ValueError:
        raise ValueError('萌享代理格式错误，请使用 http://主机:端口 或 https://主机:端口') from None
    session.proxies.update({'http': proxy, 'https': proxy})


def _setup(session, settings, optional=False):
    _configure_proxy(session, settings.get('proxy'))
    session.headers['Cache-Control'] = 'no-cache'
    cookie = (settings.get('cookie') or '').strip()
    cookie = re.sub(r'^cookie:\s*', '', cookie, flags=re.I)
    if not cookie:
        if optional:
            return
        raise ValueError('未配置萌享 Cookie，请在任务设置中填写')
    for item in cookie.rstrip('; ').split(';'):
        name, sep, value = item.strip().partition('=')
        if not sep or not name or not item.isascii() or '\r' in item or '\n' in item:
            raise ValueError('请填写有效的萌享 Cookie（单行 name=value; ...）')
        session.cookies.set(name, value, domain='moeshare.cc', secure=True)


class LoginForm(HTMLParser):
    def __init__(self):
        super().__init__()
        self.active = False
        self.fields = {}
        self.image = None

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == 'form':
            self.active = (a.get('name') == 'login' and a.get('method', '').lower() == 'post'
                           and urljoin(LOGIN, a.get('action', '')) == LOGIN)
        elif self.active and tag == 'input':
            self.fields[a.get('name')] = a.get('value', '')
        elif self.active and tag == 'img':
            url = urljoin(LOGIN, a.get('src', ''))
            if url.startswith('https://moeshare.cc/ckquestion.php?'):
                self.image = url

    def handle_endtag(self, tag):
        if tag == 'form':
            self.active = False


_challenges = {}
_login_lock = threading.Lock()


def _expire(token):
    with _login_lock:
        entry = _challenges.pop(token, None)
    if entry:
        entry[1].close()


def begin_login(proxy):
    session = requests.Session()
    try:
        _configure_proxy(session, proxy)
        response = session.get(LOGIN, timeout=15, allow_redirects=False)
        _check(response)
        form = LoginForm()
        form.feed(response.content.decode('utf-8', errors='replace'))
        if not form.image or not form.fields.get('qkey') or form.fields.get('step') != '2':
            raise ValueError('未识别到萌享登录表单或验证问答，请检查站点页面')
        image = session.get(form.image, headers={'Referer': LOGIN}, timeout=15, allow_redirects=False)
        _check(image)
        mime = image.headers.get('Content-Type', '').split(';')[0].strip().lower()
        if mime not in ('image/png', 'image/jpeg', 'image/gif', 'image/webp') or not 0 < len(image.content) <= 524288:
            raise ValueError('萌享未返回有效的验证图片')
        token = secrets.token_urlsafe(32)
        with _login_lock:
            if len(_challenges) >= 8:
                raise ValueError('等待验证的请求太多，请稍后再试')
            _challenges[token] = (time.monotonic()+180, session, proxy, form.fields['qkey'])
        timer = threading.Timer(180, _expire, args=(token,))
        timer.daemon = True
        timer.start()
        return {'token': token, 'image': f'data:{mime};base64,' + base64.b64encode(image.content).decode('ascii')}
    except Exception:
        session.close()
        raise


def finish_login(proxy, body):
    with _login_lock:
        entry = _challenges.pop(body.get('token', ''), None)
    if not entry:
        raise ValueError('验证已失效，请重新获取图片')
    expires, session, original_proxy, qkey = entry
    with session:
        if expires <= time.monotonic() or original_proxy != proxy:
            raise ValueError('验证已过期或代理已变化，请重新获取图片')
        fields = {key: body.get(key, '') for key in ('pwuser', 'pwpwd', 'lgt', 'question', 'customquest', 'answer', 'qanswer')}
        if (not all(isinstance(v, str) and len(v) <= 256 for v in fields.values())
                or not fields['pwuser'].strip() or not fields['pwpwd'] or not fields['qanswer'].strip()
                or fields['lgt'] not in ('0', '2') or fields['question'] not in {str(n) for n in range(-1, 9)}
                or (fields['question'] != '0' and not fields['answer'])
                or (fields['question'] == '-1' and not fields['customquest'])):
            raise ValueError('请填写账号、密码、验证问答和已设置的安全问题')
        fields.update(step='2', forward='', jumpurl='https://moeshare.cc/index.php',
                      qkey=qkey, hideid='0', cktime='31536000', submit='')
        response = session.post(LOGIN, data=fields, headers={'Referer': LOGIN}, timeout=20, allow_redirects=False)
        if response.status_code not in (302, 303):
            _check(response)
        home = session.get(HOME, timeout=15, allow_redirects=False)
        _check(home)
        try:
            user = _parse_page(home, HomePage)
        except ValueError:
            raise ValueError('登录未确认，请检查账号、密码、安全问题与验证问答，再重新获取图片') from None
        cookie = requests.cookies.get_cookie_header(session.cookies, requests.Request('GET', HOME).prepare())
        if not cookie:
            raise ValueError('未获得可保存的登录会话')
        # 用即将保存的 Cookie 新建会话复核，避免仅当前内存会话可用。
        with requests.Session() as check:
            _setup(check, {'proxy': proxy, 'cookie': cookie})
            if _home(check).uid != user.uid:
                raise ValueError('保存前复核登录身份不一致')
        return cookie


def diagnose(config):
    """只请求个人中心，不执行签到或任何积分操作。"""
    lines = []
    with requests.Session() as session:
        try:
            _setup(session, config.get('settings', {}), optional=True)
        except ValueError as exc:
            return {'ok': False, 'detail': str(exc)}
        if session.trust_env:
            proxies = requests.utils.get_environ_proxies(HOME)
            mode = '环境代理' if requests.utils.select_proxy(HOME, proxies) else '环境设置（直连）'
        else:
            mode = '自定义代理' if session.proxies else '强制直连'
        lines.append(f'连接方式：{mode}')
        has_user = any(c.name.lower().endswith('winduser') and c.value for c in session.cookies)
        lines.append(f'Cookie：{len(session.cookies)} 项，' + ('检测到' if has_user else '未检测到') + ' winduser（仅供参考）')
        try:
            response = session.get(HOME, timeout=20, allow_redirects=False)
        except requests.exceptions.ProxyError:
            lines.append('代理连接失败，请检查飞牛容器到代理的网络、端口和认证')
        except requests.RequestException as exc:
            lines.append(f'请求失败：{type(exc).__name__}')
        except ValueError:
            lines.append('连接参数或代理凭据编码有误')
        else:
            lines.append(f'个人中心：HTTP {response.status_code}')
            try:
                page = _parse_page(response, HomePage)
            except ValueError as exc:
                lines.append(str(exc))
            else:
                status = {True: '今日已打卡', False: '今日未打卡', None: '未识别打卡按钮'}[page.done]
                lines.append(f'已登录，{status}')
                if page.done is False and not page.verify:
                    lines.append('缺少打卡校验参数')
                return {'ok': page.done is True or (page.done is False and bool(page.verify)), 'detail': '\n'.join(lines)}
    return {'ok': False, 'detail': '\n'.join(lines)}


def run(config):

    try:
        with requests.Session() as session:
            _setup(session, config.get('settings', {}))

            page = _home(session)
            if page.done:
                return _after_punch(session, page.uid, '萌享今日已打卡')
            if not page.verify:
                return {'ok': False, 'detail': '个人中心缺少 verifyhash，未提交打卡'}

            response = session.post(
                PUNCH, params={'action': 'punch', 'verify': page.verify}, data={'step': '2'},
                headers={'Referer': HOME, 'X-Requested-With': 'XMLHttpRequest'},
                timeout=20, allow_redirects=False,
            )
            _check(response)
            # phpwind 返回的是供 JS eval 的内容；不执行它，以同一用户的按钮状态为准。
            after = _home(session)
            if after.uid == page.uid and after.done:
                return _after_punch(session, page.uid, '萌享每日打卡成功')
            return {'ok': False, 'detail': '提交后未确认打卡成功，请检查个人中心'}
    except requests.exceptions.ProxyError:
        return {'ok': False, 'detail': '萌享代理连接失败，请检查代理地址、认证和容器网络'}
    except requests.RequestException as exc:
        return {'ok': False, 'detail': f'萌享请求失败：{type(exc).__name__}'}
    except UnicodeError:
        return {'ok': False, 'detail': '萌享请求编码错误，请检查代理凭据和 Cookie 格式'}
    except ValueError as exc:
        return {'ok': False, 'detail': str(exc)}
