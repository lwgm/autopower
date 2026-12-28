# AutoPower 2.0.x 重构设计

本文档是 2.0.x 统一网关 + 权限分层重构的实现契约。所有模块应严格遵守这里的字段、接口和行为。

## 1. 目标与边界

- Web 应用以 fnOS 包用户 `AutoPower` 运行，通过 fnOS 统一网关访问，不再使用 `index.cgi`。
- 生命周期脚本以 root 运行（`config/privilege` 为 `run-as: root`），以便安装/升级时自动部署执行器、自动修正权限，卸载时自动清理。
- 关机、写 RTC 等 root 操作由一个独立安装的只做固定动作的 root 执行器完成；Web 服务由 `cmd/main` 用 `setpriv` 降权到 `AutoPower`，长期对外服务的进程不是 root。
- 每条规则支持 `skipHolidays`（界面名称：**法定节假日跳过**），默认 `false`。
- 只跳过节假日数据中 `isOffDay == true` 的日期；普通周末由星期选择决定；调休补班日（`isOffDay == false`）不跳过。
- 跳过表示当天不执行该条规则，不补执行。开机/关机规则相互独立。
- 保留“同一星期几 + 同一动作只能配置一条规则”的约束；不做节假日专用时间、重叠规则优先级。
- 移除旧 `smartSkip`、`workday`、`holiday` 运行时逻辑；旧配置加载时只做兼容归一（`workday -> 周一至周五`，`holiday -> 周六、周日`，忽略 `smartSkip`）。
- 统一网关要求 `os_min_version >= 1.1.3100`。

## 2. 文件布局

```text
app/
  server/
    autopower_core.py          # 纯调度核心
    autopower_holidays.py      # 节假日抓取、校验、缓存
    autopower_server.py        # 包用户 HTTP 服务
    autopower_executor.py      # root 执行器 + 安装/卸载系统单元
  www/
    index.html / app.js / styles.css / vue.global.prod.js / favicon.png
  ui/
    config                     # gateway 入口配置
    images/...
cmd/
  main / install_callback / upgrade_callback / uninstall_callback / ...
  common.sh                  # 生命周期共享函数（权限修正、自动部署/卸载执行器）
config/
  privilege / resource
manifest
tests/
  test_core.py / test_holidays.py
  test_server.py
  test_executor.py
docs/ARCHITECTURE.md
README.MD
.github/workflows/...
wizard/uninstall
```

旧的 `app/ui/index.cgi`、`app/server/poweron.sh`、`poweroff.sh`、`upholiday.sh`、`autopoweron.service`、`autopoweroff.service` 必须删除。**不要把可被包用户修改的脚本留在旧 root 单元会执行的路径上。**

## 3. 统一网关接入

`app/ui/config`：

```json
{
  ".url": {
    "AutoPower.Application": {
      "title": "AutoPower",
      "icon": "images/icon_{0}.png",
      "type": "iframe",
      "protocol": "",
      "gatewayPrefix": "/app/AutoPower",
      "gatewaySocket": "app.sock",
      "url": "/app/AutoPower",
      "allUsers": false,
      "control": { "accessPerm": "readonly" }
    }
  }
}
```

`manifest` 使用 `platform=all`（纯 Python/Bash，无架构相关二进制）、`os_min_version=1.1.3100`、`ctl_stop=true`、`checkport=false`。目标版本 `2.0.6`。

`cmd/main` 在 fnOS 上由 root 调用，先用 `/usr/bin/setpriv --reuid=<AutoPower> --regid=<AutoPower> --init-groups` 降权，再以包用户启动：

```text
/usr/bin/python3 -I <TRIM_APPDEST>/server/autopower_server.py \
  --socket <TRIM_APPDEST>/app.sock \
  --app-dir <TRIM_APPDEST> \
  --var-dir <TRIM_PKGVAR> \
  --web-dir <TRIM_APPDEST>/www
```

Python 脚本使用 `-I` 隔离模式，脚本内部把自身目录加入 `sys.path` 后再导入同目录模块。

网关会把 `/app/AutoPower/...` 转发到 Unix Socket。服务端必须同时兼容：
- 路径带 `/app/AutoPower` 前缀：`/app/AutoPower/api/state`、`/app/AutoPower/`
- 路径不带前缀（本地测试）：`/api/state`、`/`
- `/app/AutoPower` 无尾斜杠时 302 到 `/app/AutoPower/`

静态资源使用相对路径 `./styles.css`、`./app.js`、`./vue.global.prod.js`。

### 3.1 API 认证与通用约束

- 所有 `/api/*` 请求必须带网关注入的可信 Header：`X-Trim-Userid` 非空且 `X-Trim-Isadmin`（大小写不敏感）为 `true`。缺失或非管理员返回 HTTP 403 JSON，不依赖 `allUsers`。
- API 只接受 `Content-Type: application/json` 的 `POST`（写接口）；错误 Content-Type 返回 415，方法错误返回 405。
- 请求体上限 64 KiB，超出返回 413；只接受合法 JSON，非法返回 400。
- Auth 失败、校验失败、冲突、服务错误都必须返回非 JSON 可解析以外的明确 HTTP 状态码和 JSON：
  `{"status":"error","error":"<code>","message":"<中文提示>"}`。
- 不得把异常堆栈返回给客户端。
- 静态文件只允许 `web-dir` 内普通文件，按 realpath + commonpath 校验，拒绝 `..`、符号链接逃逸。
- 服务端可以在 127.0.0.1 TCP 上运行用于本地开发/测试（CLI 参数）；生产只传 `--socket`。
- Unix Socket 必须显式收紧权限（0600），防止其他本地用户绕过网关伪造可信 Header 直连 API。

## 4. 数据格式

### 4.1 配置（`<var>/setscheduler.json`）

```json
{
  "enabled": true,
  "rules": [
    {
      "dayType": ["1", "2", "3", "4", "5"],
      "powerAction": "OFF",
      "hour": "01",
      "minute": "40",
      "skipHolidays": true
    }
  ]
}
```

- `dayType`：字符串数组，值只能是 `"1"`..`"7"`（周一到周日）。旧数据中的字符串形式也接受，归一成数组；`"workday"` 归一为周一至周五，`"holiday"` 归一为周六、周日。
- `powerAction`：只能是 `"ON"` 或 `"OFF"`。
- `hour` / `minute`：规范化为两位数字字符串；接受 `"1"`/`1`/`"01"`，但值域必须是 0–23 / 0–59；拒绝含其他字符的值。
- `skipHolidays`：必须是布尔值，缺失默认 `false`。
- 旧字段 `priority`、`smartSkip` 等可被忽略，不进入规范输出。
- 服务端校验：`enabled` 必须是布尔值；`rules` 必须是数组；同一 `(星期, 动作)` 对不能出现在两条规则中。错误消息用中文。
- 保存必须原子替换（临时文件 + `os.replace`），UTF-8 无 BOM。

### 4.2 节假日缓存（`<var>/holiday-data.json`）

```json
{
  "schemaVersion": 1,
  "updatedAt": "2026-12-27 22:40:00",
  "years": {
    "2026": {
      "fetchedAt": "2026-12-27 22:40:00",
      "source": "https://...",
      "days": [
        {"date": "2026-01-01", "isOffDay": true, "name": "元旦"}
      ]
    },
    "2027": { "fetchedAt": "...", "source": "...", "days": [] }
  }
}
```

- 每个日期一条；`isOffDay` 布尔；`name` 可缺省/字符串。
- 只写入通过校验的年份数据；某年下载失败保留旧数据，不用错误页覆盖。
- 普通周末不在 `days` 中；`isOffDay=true` 才是法定放假日。
- 旧 `<var>/edf.json` 仅用于首次迁移加载（格式为 `{"year": 2026, "days": [...]}`），迁移后写新格式。
- 数据文件缺失/损坏时调度 fail-open（按非节假日执行），界面和日志必须告警。

### 4.3 执行器状态（`/var/lib/autopower/status.json`，root 所有，644）

```json
{
  "version": "2.0.1",
  "varDir": "/vol1/@appdata/AutoPower",
  "lastTickAt": "2026-12-27 22:44:02",
  "lastResult": "ok",
  "message": "",
  "warnings": [],
  "configSha256": "<sha256 raw bytes of setscheduler.json>",
  "holidaySha256": "<sha256 raw bytes of holiday-data.json or empty>",
  "nextOn": "2027-01-04 18:00:00",
  "nextOff": "2027-01-04 01:40:00",
  "rtcTarget": 1798,
  "lastPoweroffKey": "2026-12-28 01:40"
}
```

`lastResult` 为 `"ok"` 或 `"error"`；RTC 相关硬件警告记录到 `warnings`，不阻断关机规则。`lastTickAt` 在 tick 和 on-boot 时更新。安装版本写在 `/usr/local/lib/autopower/VERSION`。

## 5. 核心模块接口（`autopower_core.py`）

```python
LOOKAHEAD_DAYS = 32
EXECUTOR_VERSION = "2.0.1"

class ValidationError(ValueError): ...

def normalize_config(raw, *, require_enabled: bool = False) -> dict
# 返回 {"enabled": bool, "rules": [canonical rules]}

def canonical_json_bytes(config: dict) -> bytes
# 规范化 JSON（ensure_ascii=False, sort_keys=True, separators=(",", ":")）

class HolidayCalendar:
    years: frozenset[int]
    updated_at: str
    def is_off(self, day: date) -> bool
    def covers(self, day: date) -> bool
    def name_for(self, day: date) -> str

def empty_calendar() -> HolidayCalendar
def parse_holiday_document(doc) -> HolidayCalendar

def next_occurrence(config: dict, action: str, calendar: HolidayCalendar,
                    now: datetime | None = None, *,
                    horizon_days: int = LOOKAHEAD_DAYS) -> datetime | None
# 返回本地 naive datetime；只在 enabled 时返回；扫描 today..today+horizon_days-1

def next_events(config: dict, calendar: HolidayCalendar,
                now: datetime | None = None, *,
                horizon_days: int = LOOKAHEAD_DAYS) -> dict
# {"next_on": datetime|None, "next_off": datetime|None, "warnings": [str]}

def is_action_due(config: dict, action: str, calendar: HolidayCalendar,
                  now: datetime | None = None) -> bool
# 当前本地时间的小时:分钟是否命中一条 enabled、星期匹配、且未跳过的规则

def format_local(dt: datetime | None) -> str | None
# "YYYY-MM-DD HH:MM:SS"；None -> None

def get_last_boot_time() -> datetime | None
# 读取 /proc/stat btime；失败返回 None
```

约定：
- 时间全部使用系统本地时区的 naive `datetime`（系统时区由 fnOS 设置）。
- `next_occurrence` 当天规则时间必须严格晚于 `now`；跨天扫描时任意时间都可。
- `skipHolidays=True` 时，仅当 `calendar.is_off(day)` 为 true 跳过；数据缺失未知日期按不跳过。
- 规则时间非法或配置非法由调用方先 normalize；核心函数对非法输入抛出 `ValidationError` 而不是返回错误计划。
- `LOOKAHEAD_DAYS=32`，必须覆盖 2026/2027 年 9 天春节等连续假期。

## 6. 节假日模块接口（`autopower_holidays.py`）

```python
class HolidayStore:
    def __init__(self, var_dir, *, fetcher=None, now_fn=None, log=None,
                 refresh_interval=21600, retry_interval=900): ...
    def load_calendar(self) -> HolidayCalendar
    def refresh_sync(self) -> dict
    def start(self) -> None
    def stop(self) -> None
    def status(self) -> dict
```

- `fetcher(year) -> dict | None`：返回 `{"days": [...]}` 的年份条目，404/失败抛异常或返回 None；测试可注入。
- 默认 fetcher 使用 HTTPS（`urllib.request`）依次尝试：
  1. `https://fastly.jsdelivr.net/gh/NateScarlet/holiday-cn@master/{year}.json`
  2. `https://raw.githubusercontent.com/NateScarlet/holiday-cn/master/{year}.json`
  校验年份、日期格式和 `isOffDay` 类型后返回 `days`（只保留 `date`、`isOffDay`、`name`）。
- 启动时 `load_calendar()` 读取 `holiday-data.json`；不存在时可从 `edf.json` 迁移生成；之后后台线程立即刷新并周期刷新。
- 抓取 **当前年 + 下一年**；某年失败或未发布时保留已有年份；清理早于当前年的年份。
- 写入使用临时文件 + `os.replace`。刷新失败不得破坏旧文件。
- `status()` 至少返回：
  ```python
  {"years": [2026, 2027], "updated_at": "...", "last_attempt_at": "...",
   "last_error": None or str, "next_year": 2027, "missing_years": [...]}
  ```

## 7. 后端服务（`autopower_server.py`）

CLI：`--socket PATH | --host HOST --port PORT`，`--app-dir DIR`，`--var-dir DIR`，`--web-dir DIR`，可选 `--executor-lib-dir`、`--executor-status-dir`、`--systemd-dir`、`--sync-timeout`（仅测试/开发覆盖，生产使用默认 `/usr/local/lib/autopower`、`/var/lib/autopower`、`/etc/systemd/system`、`4.0`）。

生产默认路径：
- `expected_version = core.EXECUTOR_VERSION`
- 执行器版本：`executor_lib_dir/VERSION`
- 执行器状态：`executor_status_dir/status.json`
- 旧单元：`systemd_dir/autopoweron.service` 或 `systemd_dir/autopoweroff.service`
- 部署命令（`shlex.quote` 拼接路径）：
  ```bash
  sudo /usr/bin/install -d -m 0755 /usr/local/lib/autopower && sudo /usr/bin/install -m 0644 <app-dir>/server/autopower_core.py <app-dir>/server/autopower_executor.py /usr/local/lib/autopower/ && sudo /usr/bin/python3 -I /usr/local/lib/autopower/autopower_executor.py install --var-dir <var-dir>
  ```
- 卸载命令：
  ```bash
  sudo /usr/bin/python3 -I /usr/local/lib/autopower/autopower_executor.py uninstall
  ```

执行器健康判定：
- `installed`：VERSION 文件存在且可读。
- `version`：VERSION 内容（strip）。
- `update_required`：已安装且（version != expected、状态中存在版本且不匹配、legacy_units 为真或状态中的 `varDir` 与当前数据目录不一致）。
- `healthy`：version == expected，legacy_units 为 false，status.version == expected，lastResult == `"ok"`，lastTickAt 可解析且距当前 <= 180 秒；`warnings` 不改变健康判定但必须展示。
- status 读取失败/缺失时 healthy=false，message 说明。
- `legacy_units`：旧 `autopoweron.service`/`autopoweroff.service` 任一存在。

### 7.1 `GET /api/state`

返回 200：

```json
{
  "enabled": true,
  "rules": [ ...canonical rules... ],
  "next_on": "2027-01-04 18:00:00",
  "next_off": "2027-01-04 01:40:00",
  "last_on": "2026-12-27 18:01:42",
  "holiday": {
    "years": [2026, 2027],
    "updated_at": "2026-12-27 22:40:00",
    "warning": null
  },
  "executor": {
    "installed": true,
    "healthy": true,
    "version": "2.0.1",
    "expected_version": "2.0.1",
    "update_required": false,
    "legacy_units": false,
    "last_tick": "2026-12-27 22:44:02",
    "last_result": "ok",
    "message": "",
    "warnings": [],
    "deploy_command": "...",
    "uninstall_command": "..."
  },
  "server_time": "2026-12-27 22:45:00"
}
```

- `next_on/next_off` 由核心按当前规则和节假日实时计算；`enabled=false` 或无可执行日期时为 `null`。
- `last_on` 为 `/proc/stat btime` 转换的本地时间，取不到为 `null`。
- 节假日 warning：若存在 `skipHolidays` 规则，且未来 32 天覆盖到了未缓存数据的年份，返回中文警告；否则 `null`。下一年未发布但未进入窗口时只在 `holiday.years` 中体现，不持续误报。
- 配置不存在时视为 `{"enabled": false, "rules": []}`；配置损坏时返回 500 JSON 错误（或明确错误状态，不要伪装成空正常配置）。
- 每次读取配置使用文件 mtime 缓存；最多 1 秒陈旧可接受。

### 7.2 `POST /api/scheduler`

请求体：`{"enabled": bool, "rules": [...]}`。

处理顺序：
1. 认证/方法/Content-Type/大小/JSON 校验；失败返回相应 4xx JSON。
2. `normalize_config(raw, require_enabled=True)`；失败 400 `invalid_config`。
3. 若 `enabled == true` 且执行器不 healthy（或 update_required/legacy_units）：返回 **409** `executor_not_ready`，带中文部署提示和完整 state；不得写配置。
4. 原子写 `<var>/setscheduler.json`（canonical JSON UTF-8 + 换行）。
5. 若 `enabled=true` 且执行器 healthy：轮询状态文件最多 `sync_timeout` 秒，等待 `status.configSha256 == 新文件sha256` 且 `lastResult == "ok"` 且 `lastTickAt` 不早于保存时间（允许同秒）；得到 `synced`。
   - 成功返回 200：`{"status":"ok","message":"规则已保存并生效","synced":true,"state":{...}}`
   - 超时未确认返回 200：`{"status":"ok","message":"规则已保存，等待执行器同步","synced":false,"state":{...}}`
6. `enabled=false`：写入后返回 200 `synced:true`（无需等待执行器；执行器会在 1 分钟内/路径触发时取消 RTC）。
7. 写文件失败返回 500 JSON。

## 8. 执行器（`autopower_executor.py`）

CLI 模式：

```text
autopower_executor.py on-boot --var-dir DIR
autopower_executor.py tick --var-dir DIR
autopower_executor.py on-shutdown --var-dir DIR
autopower_executor.py install --var-dir DIR
autopower_executor.py uninstall
```

要求：
- 必须 root（`os.geteuid() == 0`）；否则非零退出并在 stderr 说明。
- 以 `-I` 运行时显式把脚本目录加入 `sys.path` 后导入 `autopower_core`。
- 读取 `<var>/setscheduler.json`、`<var>/holiday-data.json`、标记 `<var>/.autopower-uninstalled`。
- **不要执行配置中的任意命令**；只允许固定路径的 `poweroff`/`rtcwake`，配置严格走核心校验。
- 文件读取防符号链接、限制大小（config <= 128 KiB，holiday <= 2 MiB），检查普通文件；路径固定在 `--var-dir` 下。
- 配置/节假日/标记不存在或损坏时：不关机；尝试清理 RTC；状态记录错误/警告。
- `on-boot`：计算 next_on，设置 RTC（必要时 `rtcwake -m disable`），写状态（`lastTickAt=now`、lastResult=ok/error）；**绝不触发关机**。
- `tick`：
  1. 读取并校验配置；若 `enabled=false`、标记存在、配置缺失/损坏 → 不关机，按需清 RTC，写状态。
  2. 计算 next_on/next_off，按需更新 RTC（目标变化时设置/清除）。RTC 失败记 warnings。
  3. 若 `enabled=true` 且 `core.is_action_due(config, "OFF", calendar, now)`，且当前 `"YYYY-MM-DD HH:MM"` 不同于状态中的 `lastPoweroffKey`，调用固定路径的 poweroff（`/sbin/poweroff` 或 `/usr/sbin/poweroff`）。不等待返回；写入 lastPoweroffKey。写入失败记 error，不重复无限触发。
  4. 写状态文件（原子替换，目录 `/var/lib/autopower` 755，文件 644）。
- `on-shutdown`：读取配置/标记；若 enabled 且存在 next_on → 设置 RTC 闹钟；否则 `rtcwake -m disable`。写状态（可更新 lastTickAt）。失败不影响关机流程尽量（返回 0 或记录警告；RTC 失败写 warning）。
- RTC 命令保持与旧版实机验证一致：`<rtcwake> -m no -l -t <epoch>`，清除用 `<rtcwake> -m disable`。固定路径候选 `/usr/sbin/rtcwake`、`/sbin/rtcwake`。
- `install --var-dir DIR`（在已复制到 `/usr/local/lib/autopower` 的 root 副本中执行）：
  - 校验 root、var_dir 绝对路径、目录存在；不允许符号链接/换行/`..` 等危险输入（按 `realpath` 检查）。
  - 写 VERSION（`EXECUTOR_VERSION`）。
  - 停止/禁用/删除旧 `autopoweron.service`、`autopoweroff.service` 单元（兼容 1.x 迁移）。
  - 停止/禁用同名新单元后安装：`/etc/systemd/system/autopower-rtc.service`、`autopower-tick.service`、`autopower-tick.timer`、`autopower-tick.path`，权限 644。
  - `systemctl daemon-reload`；`systemctl enable --now autopower-rtc.service autopower-tick.timer autopower-tick.path`。不要立即执行可能触发关机的 tick。`autopower-rtc.service` 的 ExecStart=on-boot 会写初始状态和 RTC。
  - 失败时非零退出并输出明确错误。
  - 新单元内容：
    - `autopower-rtc.service`：`Type=oneshot`、`RemainAfterExit=yes`、`DefaultDependencies=no`、`Conflicts=shutdown.target`、`After=local-fs.target`、`Before=shutdown.target reboot.target halt.target`、`ExecStart=... on-boot --var-dir ...`、`ExecStop=... on-shutdown --var-dir ...`、`TimeoutStopSec=30`、`WantedBy=multi-user.target`。
    - `autopower-tick.service`：`Type=oneshot`、`ExecStart=... tick --var-dir ...`。
    - `autopower-tick.timer`：`OnCalendar=*-*-* *:*:00`、`AccuracySec=1s`、`Persistent=false`、`Unit=autopower-tick.service`、`WantedBy=timers.target`。
    - `autopower-tick.path`：`PathChanged=<var>/setscheduler.json`、`PathChanged=<var>/holiday-data.json`、`PathChanged=<var>/.autopower-uninstalled`、`Unit=autopower-tick.service`、`WantedBy=multi-user.target`。如 PathChanged 对原子替换不触发，可同时加 `PathModified=`；测试验证。
- `uninstall`：
  - 停止/禁用新单元及旧单元；`rtcwake -m disable`（必须在停止 rtc 单元之后执行，避免 ExecStop 重新挂闹钟）；删除 `/etc/systemd/system/autopower-*.{service,timer,path}`、旧单元、`/usr/local/lib/autopower`、`/var/lib/autopower`；`systemctl daemon-reload`。
  - 不删除应用配置和节假日数据。

## 9. 前端

- 完全重写 [app/www/app.js] 等：移除 `index.cgi` 路径逻辑，使用 `new URL("./", document.baseURI).pathname` 作为 API base。
- 启动先加载 `/api/state`，显示加载状态；失败显示错误和重试，不得把失败当空配置。
- `fetch` 必须校验 HTTP 状态、Content-Type/JSON、业务 `status`；非 JSON（如网关错误页）显示错误。
- 所有修改（功能使能、规则、法定节假日跳过）只改本地状态，点击“应用”后一起保存；不再关闭时立即保存。
- “应用”按钮：`isDirty` 且非 loading 即可点击（即使功能关闭也可保存规则）。功能使能开启但执行器未就绪时，允许点击但后端会 409；前端显示后端中文错误并保留未保存状态，同时展示部署命令。
- 执行器未部署/需更新/异常/旧单元存在时，在页面显著位置展示告警、部署命令（等宽可换行）、复制按钮、刷新按钮、卸载命令折叠说明。
- 每行规则增加“法定节假日跳过”开关，默认关闭；提示“仅跳过法定节假日，普通周末由日期类型控制”。
- 时间显示：
  - 下一次关机时间 = `next_off`
  - 下一次开机时间 = `next_on`（新增一行）
  - 上一次开机时间 = `last_on`
  - 空值显示 `--`，不要去沿用旧变量。
- 运行状态：由后端 state + 本地开关显示“运行中 / 已停止 / 执行器未就绪 / 异常”，不要前端假定保存后运行中。
- 保存中禁用所有可修改控件（开关、下拉、删除、添加、应用）；防止异步竞态。
- 节假日数据告警显示在功能说明附近（`holiday.warning`）。
- 维持现有主题切换和视觉风格；移动端布局需覆盖新增开关/部署命令区域。
- 不显示旧“工作日、周末和单独的每天的设置……”文案。
- 成功后用响应里的完整 state 更新界面；`synced=false` 时显示“已保存，等待执行器同步”并可自动轮询状态。

## 10. 生命周期与权限

- `config/privilege`：`run-as: root`，显式 `username`/`groupname` 为 `AutoPower`。root 仅用于生命周期脚本和固定动作执行器；Web 服务由 `cmd/main` 降权运行。
- `config/resource`：`{}`（删除无用 data-share）。
- `cmd/common.sh`：共享函数：`ap_fix_runtime_permissions`、`ap_deploy_executor`、`ap_uninstall_executor`、卸载标记读写。仅 root 路径调用特权函数。
- 即时同步：执行器 systemd path 单元只监听专用目录 `<var>/.autopower-sync`（`PathChanged` 目录监听对 create/append/rename 都可靠；同时监听被原子替换的配置文件会导致 systemd 丢失触发事件）。Web 服务在每次原子写入配置/节假日缓存后，以 in-place append 方式更新 `<var>/.autopower-sync/trigger`；`install` 会创建该目录与触发文件并交给数据目录属主。执行器 tick 不读取触发文件，仅由 path 单元触发一次 tick；外部手工修改配置/节假日文件（不经过 Web 服务）由每分钟 timer 兜底。
- 权限模型：`TRIM_PKGVAR` 递归归 `AutoPower:AutoPower`；`TRIM_APPDEST/server|www|ui|config` 归 root 且包用户不可写；`TRIM_APPDEST` 自身为 `root:AutoPower` `1770`（sticky），包用户只能创建/删除自己的 `app.sock`，不能改名/删除 root 所有的应用文件。
- `cmd/main`：root 或包用户运行；`start` 时（root）自动修正权限并调用 `ap_deploy_executor` 幂等确保执行器已安装，然后以 `setpriv` 降权到 `AutoPower` 启动 Python 服务；PID 校验同时核对 `/proc/<pid>/cmdline`、属主、`--socket`；等待 socket 真正可连接；`stop`/`status` 只管理 Web 服务，不停止/禁用 root 执行器、不清 RTC（系统关机/升级也会调用生命周期脚本）。本地非 root 开发可跳过 root 专属步骤；`AUTOPOWER_SKIP_EXECUTOR=1` 仅用于本地测试。
- `cmd/install_callback`：root 路径自动 `ap_fix_runtime_permissions`、清理 `.autopower-uninstalled`、`ap_deploy_executor`；自动部署失败时记录日志并在 `TRIM_TEMP_LOGFILE` 给出兜底提示（退出 0，让 Web UI 仍可展示页面与兜底命令）。非 root 兼容路径只做权限探测与标记清理。
- `cmd/upgrade_callback`：与安装回调相同：自动修正权限、清理标记、自动安装/更新执行器（同时清理旧单元）；无需手工 chown/部署。
- `cmd/uninstall_callback`：root 路径先 `ap_uninstall_executor`（停止/禁用/删除 systemd 单元、清除 RTC、删除 `/usr/local/lib/autopower` 与 `/var/lib/autopower`），再按向导保留/删除数据；若自动卸载失败则写入 `.autopower-uninstalled` 标记并保留兜底命令提示。非 root 兼容路径写入标记并提示管理员卸载执行器。
- `wizard/uninstall` 说明执行器会自动卸载，并保留失败时的兜底命令提示。
- 旧 root 单元 `autopoweron.service`/`autopoweroff.service` 不随包提供，由执行器 install 清理。
- 升级遗留权限（旧 root 版数据目录 root:root 770）：升级回调以 root 自动 `chown -R AutoPower:AutoPower` 修正；自动修复失败时在错误/README 中给出兜底命令。
- 不保留 `index.cgi`。

## 11. 测试与验收

必须覆盖：
- 核心：skipHolidays 跳过/不跳过、普通周末、补班日、9 天春节、32 天窗口、旧配置归一、非法输入拒绝（含命令注入字符串）。
- 节假日：当前+下一年抓取、404/无效 HTML 不覆盖旧缓存、原子写入、旧 edf 迁移、缓存缺失 fail-open 告警。
- 服务端：403/405/415/413/400/409/500 路径；不泄漏异常；API 正常读写；执行器未就绪拒绝启用；保存后等待同步；静态文件与网关前缀；防路径穿越。
- 执行器：on-boot/tick/on-shutdown 使用注入的固定命令桩测试；精确分钟才关机；disabled/损坏配置/未安装标记不关机；RTC 设置/清除；状态文件与哈希；安装单元内容与卸载清理（使用可注入目录/命令桩，不实操本机系统）。
- 前端：Playwright 或人工验证加载失败、保存失败、409 部署提示、开关 dirty/应用、节假日跳过、时间显示、并发禁用。
- 生命周期：`bash -n`；WSL/Linux 下用临时环境跑 `cmd/main start/status/stop`（root 降权分支与本地非 root 分支）与 Python 服务；socket 就绪；安装/升级/卸载回调的权限修复、标记与自动部署分支（使用 `AUTOPOWER_SKIP_EXECUTOR=1` 或真实 fnOS 验证）。
- 打包：fnpack 构建并通过静态检查（无 index.cgi/旧脚本/DS_Store；manifest/platform/privilege/entry 正确）。
- 真机（若部署）：统一网关 `/app/AutoPower/` 可访问，admin header 正常，安装/升级后执行器自动部署且健康、Web 进程以 `AutoPower` 运行、定时关机与 RTC 历史验证。部署前须与用户确认。

## 12. 范围外

- 节假日专用时间表、重叠规则优先级/回退。
- 调休补班日自动并入“工作日”匹配（只做 isOffDay 跳过）。
- 完整迁移历史日志/数据清理（保留旧日志文件即可）。
