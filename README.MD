# AutoPower

[![](https://img.shields.io/badge/powered_by-dsh-4D6BFE?style=flat-square&logo=deepseek&logoColor=white)](https://github.com/deepseek-ai/deepseek-harness)

AutoPower 是飞牛 fnOS 上的定时开关机应用：按星期与时间设置开机、关机计划，关机由系统执行，开机通过主板 RTC 唤醒闹钟实现。

2.0.x 的架构变化：

- Web 界面通过 fnOS **统一网关**访问（入口 `/app/AutoPower/`），不再使用 `index.cgi`；
- Web 服务以低权限包用户 `AutoPower` 运行，**不以 root 身份对外提供 UI/API**；
- 定时关机、写 RTC 等固定特权动作由独立的 root 执行器完成；**安装/升级时由 root 生命周期脚本自动部署或更新执行器，卸载时自动清理**，不需要用户手工敲命令；
- 每条规则支持“法定节假日跳过”。

> 系统要求：fnOS >= **1.1.3100**（统一网关）；支持 x86_64 与 ARM（纯 Python/Bash，`platform=all`）。主机需要系统自带的 `/usr/bin/python3`、`/usr/bin/setpriv`、`rtcwake` 与 `systemctl`（后两者仅 root 执行器和生命周期脚本使用）。

## 功能特性

- **定时关机**：按星期选择日期、设置 `HH:MM`，到点由 root 执行器调用固定路径的 `poweroff`。
- **定时开机**：通过 `rtcwake` 写入 RTC 唤醒闹钟；执行器在开机、关机、规则/节假日变化时自动更新或清除闹钟。
- **法定节假日跳过**：每条规则独立开关，默认关闭。
  - 只跳过节假日数据中 `isOffDay == true` 的日期（法定放假日）；
  - 普通周末是否执行完全由规则的星期选择决定；
  - 调休补班日（`isOffDay == false`）**不**跳过；
  - 跳过表示当天不执行该规则，**不补执行**；
  - 开机规则与关机规则相互独立。
- **规则约束**：同一“星期几 + 同一动作（开机/关机）”只能配置一条规则。
- **节假日数据**：自动抓取当前年与下一年，依次尝试 jsDelivr 与 GitHub 源；缓存在 `<数据目录>/holiday-data.json`，每 6 小时刷新，失败时 15 分钟后重试；某年未发布或网络失败时保留旧数据。缓存缺失/损坏时按非节假日执行（fail-open），并在页面与日志告警。
- **状态展示**：下一次开机、下一次关机、上一次系统开机时间、执行器健康状态与警告、节假日数据状态。
- **旧数据兼容**：旧配置中 `dayType: "workday"` 归一为周一至周五，`"holiday"` 归一为周六、周日，旧 `smartSkip` 被忽略；旧 `edf.json` 首次加载时自动迁移为新的节假日缓存格式。旧的工作日/节假日运行模式已移除。

## 目录与数据位置

| 项 | 位置 |
| --- | --- |
| 应用安装目录 | `TRIM_APPDEST`，通常为 `/var/apps/AutoPower/target`（`/vol1/@appcenter/AutoPower`） |
| 运行时数据目录 | `TRIM_PKGVAR`，通常为 `/vol1/@appdata/AutoPower`（卷号随安装位置变化，可用 `readlink -f /var/apps/AutoPower/var` 查看） |
| 调度规则 | `<数据目录>/setscheduler.json` |
| 节假日缓存 | `<数据目录>/holiday-data.json`（旧版 `edf.json` 会被迁移读取） |
| 卸载标记（兜底） | `<数据目录>/.autopower-uninstalled` |
| 服务 Socket | `<应用目录>/app.sock`（fnOS 统一网关转发目标） |
| 服务 PID / 日志 | `<数据目录>/app.pid`、`<数据目录>/server.log` |
| 生命周期日志 | `<数据目录>/deploy.log`、`upgrade.log`、`uninstall.log` |
| root 执行器文件 | `/usr/local/lib/autopower/`（`autopower_core.py`、`autopower_executor.py`、`VERSION`） |
| 执行器状态 | `/var/lib/autopower/status.json` |
| 执行器 systemd 单元 | `/etc/systemd/system/autopower-rtc.service`、`autopower-tick.service`、`autopower-tick.timer`、`autopower-tick.path` |

## 安装

1. 从 Releases 获取 `AutoPower` 2.0.6 的 `.fpk` 安装包（需要 fnOS >= 1.1.3100）。
   - GitHub Actions 自动构建的包为 `fnpack build --nosign` 生成的**未签名包**，仅用于本地/测试安装，不能提交应用商店上架；如果应用中心拒绝未签名包，请使用开发者证书在本地签名后安装（见“打包与发布”）。
2. 在 fnOS「应用中心 → 手动安装」中上传 `.fpk` 并安装。
3. 打开 AutoPower 页面，直接设置规则并点击“应用”。**不需要**再复制或输入任何命令。

安装时 `cmd/install_callback` 以 root 自动完成：

- 把数据目录 `TRIM_PKGVAR` 交给包用户 `AutoPower`，修正旧版本升级遗留的文件属主；
- 清理上次卸载遗留的 `.autopower-uninstalled` 标记；
- 把 `autopower_core.py` / `autopower_executor.py` 复制到 root 所有的 `/usr/local/lib/autopower/`，执行执行器安装：写入 `VERSION`，清理 1.x 遗留的 `autopoweron.service`/`autopoweroff.service`，安装并启用 `autopower-rtc.service`、`autopower-tick.service`、`autopower-tick.timer`、`autopower-tick.path`；
- 随后 `cmd/main start` 在启动 Web 服务前再次校验并修正权限、确保执行器已安装（幂等自愈），然后把 Web 服务降权到 `AutoPower` 启动。

> 页面正常应显示“执行器运行正常”。如果自动部署失败（例如系统缺少 `systemctl`/`rtcwake` 或存储卷只读），页面会保留告警并给出兜底的“部署 / 更新命令”，此时才需要管理员手工执行；正常情况下无需操作。

## 自动部署与故障恢复

定时关机、写 RTC 需要 root 权限，因此由一个**独立安装**的 root 执行器完成。它由 root 生命周期脚本自动安装到 `/usr/local/lib/autopower/` 并启用 systemd 单元，**不是**由包用户可写的应用目录直接以 root 运行。执行器只做以下固定动作：

- 读取并严格校验数据目录中的规则/节假日缓存；
- 到点调用固定路径的 `poweroff`；
- 通过固定路径的 `rtcwake` 设置/清除 RTC 唤醒闹钟；
- 管理自己的 systemd 单元和状态文件，并接受 `install`/`uninstall` 以更新或移除自身。

它不执行配置中的任意命令，不解析 shell，不访问网络。

如果页面仍出现“执行器尚未部署”“检测到旧版 systemd 单元”“执行器需要更新”或“执行器运行异常”，表示自动部署/更新没有成功或执行器健康检查未通过。此时保存“已启用”的规则会被后端以 **409 `executor_not_ready`** 拒绝，规则不会写入；页面会显示后端的中文错误并保留未保存的编辑。排查顺序：

1. 查看 `<数据目录>/deploy.log`、`upgrade.log`、`server.log` 中的错误，确认存储卷可写、系统自带 `systemctl` 与 `rtcwake`；
2. 在页面告警区域复制“兜底部署 / 更新命令”（典型形式如下，路径以页面实际显示的为准）：

   ```bash
   sudo /usr/bin/install -d -m 0755 /usr/local/lib/autopower && sudo /usr/bin/install -m 0644 /var/apps/AutoPower/target/server/autopower_core.py /var/apps/AutoPower/target/server/autopower_executor.py /usr/local/lib/autopower/ && sudo /usr/bin/python3 -I /usr/local/lib/autopower/autopower_executor.py install --var-dir /vol1/@appdata/AutoPower
   ```

3. 执行后点击页面“刷新”或“立即刷新”，确认执行器状态恢复健康。

> 兜底命令以 root 身份安装并启用执行器，请仅在确认 AutoPower 安装包来源可信时执行，并确保命令中的路径与你的实际应用目录、数据目录一致。

执行器状态中的 `warnings`（例如 RTC 写入失败、节假日数据缺失按非节假日继续）会在页面的健康或告警区域展示，但不改变“是否已部署/版本是否匹配”的判定；请根据警告内容排查硬件 RTC、网络或权限问题。

保存规则或节假日数据更新后，Web 服务会原子写入配置并追加写 `<数据目录>/.autopower-sync/trigger` 触发文件；执行器的 systemd path 单元只监听 `.autopower-sync` 目录变化，收到触发后立即执行一次 tick（无需等待下一分钟），因此正常保存后页面会很快显示“规则已保存并生效”，不会长时间停在“等待执行器同步”。外部手工修改配置/缓存文件（不经过 Web 服务）由每分钟 timer 兜底同步。

## 统一网关与访问控制

- 入口配置见 `app/ui/config`：入口 key 为 `AutoPower.Application`，`gatewayPrefix` 与 `url` 为 `/app/AutoPower`，`gatewaySocket` 为 `app.sock`，`type` 为 `iframe`；`allUsers=false`，`control.accessPerm=readonly`。
- 生产环境不监听宿主端口：`cmd/main` 以 `/usr/bin/setpriv` 把 Web 服务降权到包用户 `AutoPower` 后启动 `/usr/bin/python3 -I <应用目录>/server/autopower_server.py --socket <应用目录>/app.sock --app-dir <应用目录> --var-dir <数据目录> --web-dir <应用目录>/www`。fnOS 网关把 `/app/AutoPower/...` 转发到该 Unix Socket。
- 所有 `/api/*` 请求必须携带网关注入的 `X-Trim-Userid`（非空）与 `X-Trim-Isadmin: true`（大小写不敏感）；缺失或非管理员返回 `403` JSON。写接口只接受 `Content-Type: application/json` 的 `POST`，请求体上限 64 KiB。
- 接口的管理员校验不依赖 `allUsers`：即使入口对用户可见，非管理员调用 API 也会得到 403 JSON。

## 升级

### 1.x → 2.0.x

直接在应用中心将 AutoPower 升级到 2.0.6（要求 fnOS >= 1.1.3100）即可，不需要手工执行 chown 或部署命令：

1. 升级后 `cmd/upgrade_callback` 以 root 自动把数据目录及其中的旧文件交给 `AutoPower`，清理历史卸载标记；
2. 自动安装/更新 root 执行器，并清理 1.x 遗留的 `autopoweron.service` / `autopoweroff.service`；
3. 自动修正应用目录权限（应用代码 root 所有；target 目录 `root:AutoPower` `1770`）；
4. 旧配置会自动归一（`workday` → 周一至周五，`holiday` → 周六、周日，`smartSkip` 忽略）；按需为每条规则开启“法定节假日跳过”，点击“应用”保存。

升级完成后页面应直接显示执行器健康，无需手工操作。若自动步骤失败，按上一节“自动部署与故障恢复”处理；权限问题也可在管理员确认后执行兜底命令：

```bash
sudo chown -R AutoPower:AutoPower /vol1/@appdata/AutoPower
```

（路径以实际 `TRIM_PKGVAR` 为准；该命令只修改所有者，不删除规则、节假日缓存或日志。）

> 2.0.x 包中已删除旧 `index.cgi`、`poweron.sh`、`poweroff.sh`、`upholiday.sh` 与旧 service 文件；旧 root 单元由升级回调中的执行器安装自动清理。如需回退 1.x，请先卸载 2.0.x 应用（会自动卸载执行器并清理 RTC），再安装 1.x 包。

### 2.x → 2.x

正常在应用中心升级即可；升级回调会自动更新权限、清理旧单元并更新执行器，无需手工命令。

## 卸载

在应用中心卸载 AutoPower，卸载向导会让你选择数据处理方式：

- **保留数据（推荐）**：保留规则、节假日缓存与日志；重装后数据可恢复。
- **删除数据**：删除数据目录内的规则、节假日缓存与日志等全部数据。

无论选择哪种方式，卸载回调 `cmd/uninstall_callback` 都会以 root **自动停止并卸载 root 执行器**：停止/禁用相关 systemd 单元、清除 RTC 闹钟、删除 `/usr/local/lib/autopower` 与 `/var/lib/autopower`，然后按向导处理应用数据。**正常卸载不需要管理员手工执行命令。**

如果执行器自动卸载失败，回调会写入 `<数据目录>/.autopower-uninstalled` 标记，让仍安装的执行器在下一 tick 停止调度并清除 RTC，同时在页面/日志中给出兜底卸载命令；管理员可在卸载前后执行：

```bash
sudo /usr/bin/python3 -I /usr/local/lib/autopower/autopower_executor.py uninstall
```

该命令会停止/禁用并删除执行器的 systemd 单元与旧单元、清除 RTC 闹钟、删除 `/usr/local/lib/autopower` 与 `/var/lib/autopower`；**不会删除应用数据**（`TRIM_PKGVAR`）。

> 在应用中心“停止/启动”应用只控制 Web 界面服务；自动开关机由页面上的“功能使能”开关控制（关闭并应用会清除 RTC 与已预约关机）。卸载应用会自动清理执行器与调度。

## 安全设计

- **权限分层**：`config/privilege` 使用 `run-as: root` 仅用于生命周期脚本执行自动部署和权限修正；Web 服务由 `cmd/main` 通过 `/usr/bin/setpriv` 降权到包用户 `AutoPower` 运行，长期对外提供 UI/API 的进程不是 root。
- **应用代码与数据分离**：`/usr/local/lib/autopower` 下的执行器代码和 `TRIM_APPDEST` 下的应用代码保持 root 所有，包用户不可修改；`TRIM_PKGVAR` 归 `AutoPower`，Web 服务只读写自己的配置/缓存/日志。应用安装目录本身为 `root:AutoPower` `1770`（带 sticky 位），包用户只能在其中创建/删除自己的 `app.sock`，不能删除或改名 root 所有的应用文件。
- **root 执行器隔离**：执行器只从 root 所有的 `/usr/local/lib/autopower` 运行；只执行固定的 `poweroff`（`/sbin/poweroff` 或 `/usr/sbin/poweroff`）与 `rtcwake`，不执行配置中的任意命令、不经过 `PATH` 查找；配置文件严格校验并限制大小（配置 ≤ 128 KiB、节假日 ≤ 2 MiB），防符号链接；状态文件位于 `/var/lib/autopower`。应用包不包含旧 root 单元，旧单元引用的旧脚本已删除；旧单元由执行器安装自动清理。
- **进程管理只动自己的服务**：`cmd/main` 通过 PID 文件与 `/proc/<pid>/cmdline`、属主、`--socket` 参数共同校验目标进程后才发送信号，校验失败时只清理陈旧 PID/Socket；`stop`/`status` 不触碰 root 执行器或 RTC。`start` 会幂等地修正权限并确保执行器已安装。
- **网关认证**：所有 API 依赖 fnOS 网关注入的可信 Header 校验管理员身份，不信任请求体/查询参数中的身份；非管理员 403。静态文件只允许 `web-dir` 内普通文件并做路径校验；错误响应不泄漏堆栈。
- **迁移安全**：升级/安装/卸载自动处理权限与执行器，但仅在 root 生命周期中执行；卸载数据按向导保留或删除；执行器卸载失败时保留 `.autopower-uninstalled` 标记作为保护。
- **凭据**：仓库不包含任何真机账号、密码或开发者证书；CI 不保存签名证书，只构建未签名包。

更完整的字段/接口契约见 [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md)。

## 本地开发与测试

依赖：Python 3.12+（CI 使用 3.12）、Node.js 20+（CI 使用 22）、Bash（WSL/Linux 或 Git Bash）、Git。执行器测试只使用临时目录与命令桩，不会操作本机 systemd/RTC。

```bash
# Python 单元测试（core / holidays / server / executor）
python -m unittest discover -s tests -p "test_*.py" -v

# 前端 JS 语法检查（app.js 是 ES module，按模块解析）
node --input-type=module --check < app/www/app.js

# 生命周期脚本语法检查
for f in cmd/* tests/*; do
  [ -f "$f" ] || continue
  head -n 1 -- "$f" | grep -qE '^#!.*(bash|sh)' && bash -n "$f"
done
```

### 本地运行服务（开发/调试）

服务端支持 `--host 127.0.0.1 --port <端口>` 的本地 TCP 模式（生产只使用 `--socket`）：

```bash
mkdir -p /tmp/autopower-var /tmp/autopower-lib /tmp/autopower-status /tmp/autopower-units
python3 -I app/server/autopower_server.py \
  --host 127.0.0.1 --port 18080 \
  --app-dir "$PWD/app" --var-dir /tmp/autopower-var --web-dir "$PWD/app/www" \
  --executor-lib-dir /tmp/autopower-lib --executor-status-dir /tmp/autopower-status \
  --systemd-dir /tmp/autopower-units

# 另一个终端：API 需要模拟网关的可信 Header
curl -s -H 'X-Trim-Userid: dev' -H 'X-Trim-Isadmin: true' http://127.0.0.1:18080/api/state
```

直接用浏览器打开 TCP 地址时，浏览器不会带 `X-Trim-Userid`/`X-Trim-Isadmin`，API 会返回 403；如需界面联调，请通过 fnOS 网关访问，或用 Playwright 等工具设置 `extraHTTPHeaders`。

### 本地验证生命周期脚本（WSL/Linux）

`cmd/main` 在 fnOS 上以 root 运行并自动把 Web 服务降权到 `TRIM_USERNAME`（默认 `AutoPower`）；本地开发也可以直接以包用户身份运行（跳过 root 专属步骤）。可用环境变量 `AUTOPOWER_SKIP_EXECUTOR=1` 在本地普通环境下跳过执行器 systemd/systemctl 部署，避免改动本机系统目录。

可选环境变量（主要用于本地测试）：`AUTOPOWER_START_TIMEOUT`（启动就绪超时秒数，默认 15）、`AUTOPOWER_STOP_TIMEOUT`（停止等待秒数，默认 10）、`AUTOPOWER_LOG_MAX_BYTES`（`server.log` 轮转阈值，默认 2097152，即 2 MiB）。

```bash
# 在仓库根目录、非 root 的 WSL/Linux 用户下（本地 dev 模式）
export TRIM_APPDEST="$PWD/app"
export TRIM_PKGVAR="$(mktemp -d)"
export TRIM_USERNAME="$(id -un)" TRIM_GROUPNAME="$(id -gn)"

bash cmd/main start        # 启动并等待 socket 真正可连接
bash cmd/main status; echo "status=$?"   # 运行且就绪时为 0
bash cmd/main stop         # 仅停止自己的 Python 服务
bash cmd/main status; echo "status=$?"   # 停止后为 3
cat "$TRIM_PKGVAR/server.log"
```

以 root 本地测试自动降权与回调流程时（需要系统存在 `TRIM_USERNAME` 用户与 `setpriv`）：

```bash
export TRIM_APPDEST="$PWD/app" TRIM_PKGVAR="$(mktemp -d)" \
       TRIM_USERNAME="$(id -un)" TRIM_GROUPNAME="$(id -gn)" \
       AUTOPOWER_SKIP_EXECUTOR=1 TRIM_TEMP_LOGFILE="$(mktemp)"
sudo -E bash cmd/main start
sudo -E bash cmd/main status; echo "status=$?"
sudo -E bash cmd/main stop
sudo -E bash cmd/install_callback
sudo -E env wizard_data_action=keep bash cmd/uninstall_callback
```

回调脚本在非 root 临时环境下的验证：

```bash
export TRIM_PKGVAR="$(mktemp -d)" TRIM_TEMP_LOGFILE="$(mktemp)"
export TRIM_USERNAME="$(id -un)" TRIM_GROUPNAME="$(id -gn)" TRIM_APPVER=2.0.6
bash cmd/install_callback
ls -la "$TRIM_PKGVAR"          # 应生成 deploy.log，且没有 .autopower-uninstalled
bash cmd/uninstall_callback    # 默认 wizard_data_action=keep：生成卸载标记并保留数据
wizard_data_action=delete bash cmd/uninstall_callback  # 向导字段以同名小写环境变量传入
```

> 在真实 fnOS 上 `config/privilege` 为 `run-as: root`，回调会自动修正权限并部署/卸载执行器；`AUTOPOWER_SKIP_EXECUTOR=1` 仅用于本地测试，不要在生产生命周期环境中设置。

## 打包与发布

- **CI**（`.github/workflows/ci.yml`）：在 Windows runner 上运行 Python 单元测试、`node --input-type=module --check`（前端 ESM）、全部 shell 脚本 `bash -n`，并校验 manifest、`config/privilege`、`config/resource`、`app/ui/config`、`wizard/uninstall`、旧文件已删除、`.DS_Store` 不存在以及关键文本文件为 LF 换行。
- **发布**（`.github/workflows/release.yml`）：推送 `v*` 标签时触发；固定下载官方 **fnpack 1.3.4**（Windows 版）并在执行前校验 SHA256：

  ```text
  https://static2.fnnas.com/fnpack/fnpack-1.3.4-windows-amd64
  SHA256 = 26c2b71a39c6dd27f466caac9798976d9e20e415e379087f7dbda6f28dd60dea
  ```

  CI 中**没有**开发者签名证书，因此使用 `fnpack build --nosign` 构建未签名包，Release 名称与说明会标注未签名；该包仅用于本地/测试安装，不能上架应用商店。
- 本地打包（Windows，PowerShell）：

  ```powershell
  curl.exe -fL -o fnpack.exe https://static2.fnnas.com/fnpack/fnpack-1.3.4-windows-amd64
  certutil -hashfile fnpack.exe SHA256   # 应为 26c2b71a39c6dd27f466caac9798976d9e20e415e379087f7dbda6f28dd60dea
  .\fnpack.exe build --nosign
  ```

  正式签名包需要开发者证书：先 `fnpack cert import` 导入证书，再执行 `fnpack build`（具体参数以 `fnpack cert --help` / `fnpack build --help` 为准）。Linux 上可使用官方 `fnpack-1.3.4-linux-amd64` 对应版本。

## 日志与故障排查

| 日志/状态 | 位置与用途 |
| --- | --- |
| 服务日志 | `<数据目录>/server.log`：`cmd/main` 启停日志与 Python 服务的 stdout/stderr（启动失败的最后 15 行会回显到错误对话框）；超过 2 MiB 时在下次启动前轮转为 `server.log.1`（只保留一份旧日志） |
| 安装/升级/卸载日志 | `<数据目录>/deploy.log`、`upgrade.log`、`uninstall.log`（`uninstall.log` 在保留数据或删除失败时保留；成功删除数据后目录中只留卸载标记） |
| 用户可见错误 | `TRIM_TEMP_LOGFILE`：生命周期脚本失败时由 fnOS 展示的对话框内容 |
| 执行器状态 | `/var/lib/autopower/status.json`：`lastTickAt`、`lastResult`、`warnings`、`nextOn`/`nextOff`、`rtcTarget` 等 |
| 执行器版本 | `/usr/local/lib/autopower/VERSION` |
| 执行器 systemd 日志 | `sudo journalctl -u autopower-rtc.service -u autopower-tick.service -u autopower-tick.timer -u autopower-tick.path --since today` |

常见问题：

- **页面提示“执行器尚未部署” / “执行器需要更新” / “检测到旧版 systemd 单元” / “执行器运行异常”，保存时返回 409**：正常情况下安装/升级会自动部署执行器；若仍提示，先查看 `<数据目录>/deploy.log`、`upgrade.log` 与 `server.log` 的自动部署错误，再复制页面告警区域的“兜底部署 / 更新命令”以管理员身份执行，完成后点击“刷新”。若页面提示数据目录不可写，可执行 `sudo chown -R AutoPower:AutoPower <实际数据目录>` 后重试。
- **启动失败 / 页面打不开**：查看 `<数据目录>/server.log`（必要时也看 `server.log.1`）。确认数据目录属于 `AutoPower`，且 `app.sock` 未被其他进程占用；`cmd/main` 启动前会修正权限、清理陈旧 PID/Socket，并校验 `/proc/<pid>/cmdline` 后才管理进程。`status` 只有在进程存活且 Socket 能真正连接时才返回运行中。
- **应用中心“停止/启动”后仍定时开关机**：应用中心启停只控制 Web 界面服务；请使用页面上的“功能使能”开关（关闭并应用会清除 RTC 与已预约关机），或卸载应用（会自动清理执行器与 RTC）。
- **节假日数据告警**：当前年/下一年数据尚未就绪（新年度尚未发布或无法访问 jsDelivr/GitHub）。数据缺失期间按非节假日执行（fail-open）；网络恢复后 15 分钟内会自动重试，也可稍后刷新页面查看 `holiday` 状态。旧 `edf.json` 会自动迁移。
- **到点没有关机 / 没有开机**：依次确认规则已启用并点击“应用”、`executor.healthy` 为真、规则星期包含当天；若开启了“法定节假日跳过”且当天 `isOffDay=true`，当天会被跳过且不补执行。检查 `status.json` 的 `lastResult` 与 `warnings`。定时开机还依赖主板 BIOS 支持并开启 RTC 唤醒；RTC 写入失败会记入 `warnings`，不影响关机规则。
- **保存后提示“已保存，等待执行器同步…”（服务端消息为“规则已保存，等待执行器同步”）**：执行器 tick 每分钟执行一次，稍候即可同步；页面会自动轮询状态（最长约 60 秒），若仍未确认可点击“立即刷新”。若长时间未同步，检查执行器健康状态与 `status.json`。
- **卸载后仍会自动关机/设置 RTC 开机**：说明自动卸载执行器失败；请管理员执行“兜底卸载命令”：`sudo /usr/bin/python3 -I /usr/local/lib/autopower/autopower_executor.py uninstall`，无需重装应用。
- **应用中心提示未签名/无法安装**：CI 产物是 `--nosign` 未签名包；请使用开发者证书签名的包，或仅在测试环境安装未签名包。
