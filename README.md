# AutoQD 签到管理平台

统一管理多个网站签到任务的轻量平台：Web UI 管理、每日定时执行、失败自动重试、记录持久化。

## 功能

- **任务插件化**：`tasks/` 下一个文件夹一个签到任务，启动时自动发现并接管，运行中每 30 秒扫描新增任务（免重启）
- **Web 管理界面**（端口 8080，每 10 秒自动刷新）
  - 查看：下次运行时间 / 最近结果 / 今日是否完成 / 最近签到记录
  - 操作：立即运行、启用/禁用任务
  - 配置：每日签到时刻、失败重试次数、重试间隔、任务凭据（账号密码 / Cookie）
  - 设置项来源：优先用任务脚本声明的 `SETTINGS`（含标签/必填/密码类型），未声明的任务也会列出 `config.json` 中已有的键，并可「新增字段」自行维护任意键值
  - 密码 / Cookie / Token 类字段在页面上不回显，留空保存表示沿用原值
- **统一调度**：每天按配置时刻签到；容器重启时当天未签到会立即补签
- **重试机制**：失败后按"重试次数 × 重试间隔"自动重试，提高成功率
- **记录持久化**：签到记录保存在 `data/` 目录，重启不丢失

## 内置任务

| 任务 | 说明 | 默认时刻 |
|---|---|---|
| `sd_exacg` | [sd.exacg.cc](https://sd.exacg.cc/) AI 绘图站每日签到（内置 Cloudflare 指纹绕过） | 08:30 |
| `breezeblue` | [breezeblue.ai](https://breezeblue.ai/) 每日积分领取 | 00:05 |
| `hikarinagi` | [www.hikarinagi.org](https://www.hikarinagi.org/) 每日签到（走站点 OIDC 登录 + 积分签到） | 08:40 |
| `moeshare` | [萌享 MoeShare](https://moeshare.cc/u.php) 每日打卡（Cookie 登录，已打卡则跳过） | 08:30 |

## 快速部署（拉取镜像）

```bash
mkdir -p AutoQD/tasks AutoQD/data && cd AutoQD
```

创建 `docker-compose.yml`：

```yaml
services:
  autoqd:
    image: registry.cn-hangzhou.aliyuncs.com/docker-hexb/auto-qd:latest
    container_name: autoqd
    ports:
      - "8080:8080"
    environment:
      - TZ=Asia/Shanghai
      - TASKS_DIR=/app/tasks
      - DATA_DIR=/app/data
    volumes:
      - ./tasks:/app/tasks
      - ./data:/app/data
    restart: unless-stopped
```

启动：

```bash
docker compose up -d
docker compose pull && docker compose up -d   # 以后更新
```

## 首次使用

1. 浏览器打开 `http://服务器IP:8080`
2. 每个任务点击 **编辑设置**，填写凭据：
   - `sd_exacg`：填写 `username` / `password`
   - `breezeblue`：填写浏览器登录后复制的 `cookie`（整段 Cookie 即可）
   - `hikarinagi`：填写 `account`（邮箱）/ `password`，`user_agent` 可留空用默认值
   - `moeshare`：登录 [萌享个人中心](https://moeshare.cc/u.php)，按 F12 打开「网络」并刷新，选择 `u.php`，复制「请求标头」中 `Cookie` 的完整值到任务设置。无需填写 `verifyhash`。登录失效后需重新复制。仅在可信网络或 HTTPS 下配置，勿分享 Cookie。
3. 保存后点 **立即运行** 验证，之后每天自动签到
4. 也可调整签到时刻、重试次数与间隔，保存即生效无需重启

> 出于安全考虑，仓库中的任务配置不包含凭据；首次在 UI 中填写后会持久化到 `tasks/<任务名>/config.json`（该文件已被 `.gitignore` 排除）。
> 因此部署端目录里通常只有 `task.py`、没有 `config.json`——页面会按任务脚本声明的 `SETTINGS` 直接显示账号/密码输入框，填写保存即可，无需预置文件。

### 全局代理与连接诊断

在页面右上角「全局代理」填写 `http://192.168.1.10:7890`（也支持 HTTPS 代理），再在需要的任务卡片勾选「使用代理」。地址保存在 `data/global_proxy.json`，开关保存在各任务配置的 `use_proxy`，下次请求任务时读取。Docker 中 `127.0.0.1` 指容器自身，请使用容器可达的代理地址。

四个内置任务均支持独立勾选，未勾选默认直连，不继承环境代理。升级时沿用萌享原有的显式代理地址及启用状态。清空地址后已勾选任务停止请求，不会回退到直连。代理地址（含内嵌凭据）在管理界面和状态接口明文显示，仅在可信网络开放管理端。Cookie 仍不回显。升级须同时更新平台镜像及挂载目录中的各个任务脚本，仅拉取镜像不会更新任务脚本。

更新平台镜像和萌享任务脚本后，在「编辑设置」中点「测试连接」即可从容器访问一次个人中心。采用当前表单值，Cookie 留空沿用已保存值；不保存、不签到、不领取补贴、不兑换，不写入签到记录。结果显示代理模式、Cookie 项数、HTTP 状态及登录判断，不检测实际出口 IP。

### 萌享账号登录（可选）

在萌享「编辑设置」中选择网络方式，展开「账号密码登录 · 手动验证」，先获取图片，再输入用户名或邮箱、密码、已设置的安全问题和图片问答。图片与当前网络会话绑定，3 分钟内只能提交一次。成功后立即替换 Cookie 和代理开关，其他设置仍须点保存。任务不会保存密码或答案，登录过期需再次手动验证。请只在 HTTPS 或可信内网中操作，勿对外公开管理端口。若网站返回访问验证页，请使用站点允许的访问方式；账号密码登录不能消除访问限制。

### 萌享打卡补贴与月底兑换

每天确认打卡后检查任务中心的「本月打卡补贴」（任务 54），优先领取已申请的奖励。可申请时自动申请，若已直接到账则不再领奖。申请周期为滚动 720 小时，不按自然月重置。不可领取时正常继续；提交后无法确认 +3 到账时暂缓兑换并交由平台重试，月底请及时查看任务记录。

北京时间每月最后一天，确认当天已打卡后（包括手动打过卡），按积分页「本月打卡」可用余额购买一件最高档勤奖：15 小半勤、20 中半勤、24 大半勤、27 满勤安慰、30 满勤、31 全满勤。低于 15 跳过，价格或库存异常不降档。确认对应勤奖数量增加一件后只使用一件，并核对 MB 增量（依次为 15、25、30、40、60、70）。不使用活跃度卡、红包或其他道具。若使用结果未确认，请手动核对道具箱和积分日志，不会自动重用或重新购买。

只读取「我的账户」中「本月打卡」余额，不累计积分日志。提交前会在 `data/moeshare_<UID>_<年月>.txt` 记录待确认状态，扣款、道具新增及使用后的 MB 增量均符合预期后才标记完成。若提交超时或扣款不符，先检查道具箱和积分明细，确认未成交后才可移走对应记录并在当月最后一天重新运行。请持久化 `data/`。

## 源码构建

```bash
git clone https://github.com/fhyxz001/AutoQD.git && cd AutoQD
docker compose up -d --build
```

## 添加新任务

1. 在 `tasks/` 下新建文件夹，放入 `task.py`，实现：

```python
# 声明设置项, 平台据此在 Web UI 渲染表单(不改这里也能用, 但页面只显示 config.json 已有的键)
SETTINGS = [
    {"key": "account", "label": "账号", "type": "text", "required": True},
    {"key": "password", "label": "密码", "type": "password", "required": True},
]


def run(config):
    """执行一次签到尝试"""
    settings = config.get("settings", {})
    # ... 请求目标网站 ...
    return {"ok": True, "detail": "签到成功"}
```

`SETTINGS` 也可写成 `["account", "password"]` 或 `{"account": {"label": "账号"}}`；字段还支持
`placeholder` / `help` / `default` / `secret`（`password`、`cookie`、`token` 等键名会自动按密钥处理，不回显）。

2. （可选）放入 `config.json` 定义默认配置；`settings` 中的键会自动出现在 Web UI 的编辑表单里，未在 `SETTINGS` 声明过的键同样可以直接在页面编辑或删除
3. 无需重启：平台每 30 秒扫描一次 `tasks/`，新任务目录会自动接管（列表随之出现）；**已有任务的 `task.py` 改动也会被检测并自动重载**。也可 `docker compose restart` 立即生效
   - 部署在服务器上时，先用 `git pull` 把任务目录同步到宿主机（`./tasks` 是挂载目录）
   - 确认挂载生效：`docker exec autoqd ls /app/tasks`；确认已加载：`docker logs autoqd | grep 加载任务`

## 自动构建

推送到 `master` 分支后，GitHub Actions 自动构建镜像并推送到阿里云容器镜像服务
`registry.cn-hangzhou.aliyuncs.com/docker-hexb/auto-qd`，标签为 `latest` 与 commit SHA。
需在仓库 Secrets 中配置 `ACR_USERNAME` / `ACR_PASSWORD`。
