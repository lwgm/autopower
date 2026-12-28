# AutoPower

[![](https://img.shields.io/badge/powered_by-dsh-4D6BFE?style=flat-square&logo=deepseek&logoColor=white)](https://github.com/deepseek-ai/deepseek-harness)

AutoPower 是飞牛 fnOS 上的定时开关机应用：按星期与时间设置开机、关机计划，关机由系统执行，开机通过主板 RTC 唤醒闹钟实现。

2.0.0 是一次安全与架构重构：

- Web 界面通过 fnOS **统一网关**访问（入口 `/app/AutoPower/`），不再使用 `index.cgi`；
- 应用与 Web 服务只以最小权限的包用户 `AutoPower` 运行，应用自身不再需要 root 权限；
- 定时关机、写 RTC 等特权动作全部交给一个**独立安装、只执行固定动作的 root 执行器**；
- 每条规则支持“法定节假日跳过”。

> 系统要求：fnOS >= **1.1.3100**（统一网关）；支持 x86_64 与 ARM（纯 Python/Bash，`platform=all`）。主机需要系统自带的 `/usr/bin/python3`、`rtcwake` 与 `systemctl`（后两者仅 root 执行器使用）。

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
- **状态展示**：下一次开机、下一次关机、上一次系统开机时间、执行器健康状态、节假日数据状态。
- **旧数据兼容**：旧配置中 `dayType: "workday"` 归一为周一至周五，`"holiday"` 归一为周六、周日，旧 `smartSkip` 被忽略；旧 `edf.json` 首次加载时自动迁移为新的节假日缓存格式。旧的工作日/节假日运行模式已移除。

## 目录与数据位置

| 项 | 位置 |
| --- | --- |
| 应用安装目录 | `TRIM_APPDEST`，通常为 `/var/apps/AutoPower/target` |
| 运行时数据目录 | `TRIM_PKGVAR`，通常为 `/vol1/@appdata/AutoPower`（卷号随安装位置变化，可用 `readlink -f /var/apps/AutoPower/var` 查看） |
| 调度规则 | `<数据目录>/setscheduler.json` |
| 节假日缓存 | `<数据目录>/holiday-data.json`（旧版 `edf.json` 会被迁移读取） |
| 卸载标记 | `<数据目录>/.autopower-uninstalled` |
| 服务 Socket | `<应用目录>/app.sock`（fnOS 统一网关转发目标） |
| 服务 PID / 日志 | `<数据目录>/app.pid`、`<数据目录>/server.log` |
| 生命周期日志 | `<数据目录>/deploy.log`、`upgrade.log`、`uninstall.log` |
| root 执行器文件 | `/usr/local/lib/autopower/`（`autopower_core.py`、`autopower_executor.py`、`VERSION`） |
| 执行器状态 | `/var/lib/autopower/status.json` |
| 执行器 systemd 单元 | `/etc/systemd/system/autopower-rtc.service`、`autopower-tick.service`、`autopower-tick.timer`、`autopower-tick.path` |

## 安装

1. 从 Releases 获取 `AutoPower` 2.0.0 的 `.fpk` 安装包（需要 fnOS >= 1.1.3100）。
   - GitHub Actions 自动构建的包为 `fnpack build --nosign` 生成的**未签名包**，仅用于本地/测试安装，不能提交应用商店上架；如果应用中心拒绝未签名包，请使用开发者证书在本地签名后安装（见“打包与发布”）。
2. 在 fnOS「应用中心 → 手动安装」中上传 `.fpk` 并安装。
3. 打开 AutoPower 页面。此时页面会提示 **“执行器尚未部署”**，并展示“部署 / 更新命令（需以 root 身份在 fnOS 终端执行）”与复制按钮。复制该命令，用管理员账号 SSH 登录 NAS 执行一次（见下一节）。
4. 回到页面点击刷新，确认执行器状态为健康后，再设置规则并点击“应用”。

> 新装或重装时，`cmd/install_callback` 会校验数据目录权限并清理上次卸载遗留的 `.autopower-uninstalled` 标记；这些回调只做包用户可做的事，不会执行 `sudo`、`systemctl`、`rtcwake`。

## 首次部署 / 更新 root 执行器

定时关机、写 RTC 等动作需要 root 权限，因此由一个**独立安装**的 root 执行器完成。它不在应用包内以 root 身份运行，而是由管理员 Copy 到 root 所有目录后再启用，这样包用户可写的应用文件永远不会被 root 直接执行。

部署命令由 Web 页面根据实际路径生成，**请以页面显示、可复制的那条命令为准**。典型命令（应用目录 `/var/apps/AutoPower/target`、数据目录 `/vol1/@appdata/AutoPower`）：

```bash
sudo /usr/bin/install -d -m 0755 /usr/local/lib/autopower && sudo /usr/bin/install -m 0644 /var/apps/AutoPower/target/server/autopower_core.py /var/apps/AutoPower/target/server/autopower_executor.py /usr/local/lib/autopower/ && sudo /usr/bin/python3 -I /usr/local/lib/autopower/autopower_executor.py install --var-dir /vol1/@appdata/AutoPower
```

> 该命令以 root 身份安装并启用执行器，请仅在信任 AutoPower 安装包来源时执行；安装前确认命令中的路径与你的实际应用目录、数据目录一致。

执行器 `install` 会：

- 校验以 root 身份运行、`--var-dir` 为合法的绝对路径；
- 写入 `/usr/local/lib/autopower/VERSION`；
- 停止/禁用/删除 1.x 遗留的 `autopoweron.service`、`autopoweroff.service`；
- 安装并启用四个 2.0 单元：`autopower-rtc.service`、`autopower-tick.service`、`autopower-tick.timer`、`autopower-tick.path`；
- 执行 `systemctl daemon-reload` 与 `systemctl enable --now ...`；**不会**立即触发一次可能关机的 tick（由 `autopower-rtc.service` 的 `on-boot` 初始化状态和 RTC）。

以下情况需要管理员**重新执行部署命令**：

- 首次安装后；
- 从 1.x 升级到 2.0 后（同时清理旧 root 单元）；
- 升级到执行器版本有变化的 2.x 版本后（页面提示“执行器需要更新”或“检测到旧版 systemd 单元”时）；
- 将应用数据目录迁移到其他存储卷后（执行器单元记录了数据目录路径，页面会提示数据目录不一致并需要更新）。

页面出现“执行器尚未部署”“检测到旧版 systemd 单元”“执行器需要更新”或“执行器运行异常”等告警时，保存“已启用”的规则会被后端以 **409 `executor_not_ready`** 拒绝，规则不会写入；前端会显示后端的中文错误（含部署命令）并保留未保存的编辑。请先用告警区域的“部署 / 更新命令”完成部署或更新，再点击刷新。

执行器状态中的 `warnings`（例如 RTC 写入失败、节假日数据缺失按非节假日继续）会在页面的健康或告警区域展示，但它们不改变执行器“是否已部署/版本是否匹配”的判定；请根据警告内容排查硬件 RTC、网络或权限问题。

## 统一网关与访问控制

- 入口配置见 `app/ui/config`：入口 key 为 `AutoPower.Application`，`gatewayPrefix` 与 `url` 为 `/app/AutoPower`，`gatewaySocket` 为 `app.sock`，`type` 为 `iframe`；`allUsers=false`，`control.accessPerm=readonly`。
- 生产环境不监听宿主端口：`cmd/main` 只启动 `/usr/bin/python3 -I <应用目录>/server/autopower_server.py --socket <应用目录>/app.sock --app-dir <应用目录> --var-dir <数据目录> --web-dir <应用目录>/www`。fnOS 网关把 `/app/AutoPower/...` 转发到该 Unix Socket。
- 所有 `/api/*` 请求必须携带网关注入的 `X-Trim-Userid`（非空）与 `X-Trim-Isadmin: true`（大小写不敏感）；缺失或非管理员返回 `403` JSON。写接口只接受 `Content-Type: application/json` 的 `POST`，请求体上限 64 KiB。
- 接口的管理员校验不依赖 `allUsers`：即使入口对用户可见，非管理员调用 API 也会得到 403 JSON。

## 升级

### 1.x → 2.0

2.0 的运行身份从 root 改为包用户 `AutoPower`，数据目录权限与 root 执行器都需要一次迁移：

1. **升级应用**：在应用中心将 AutoPower 升级到 2.0.0（要求 fnOS >= 1.1.3100）。
   - 如果升级/启动提示“运行时数据目录不可写”，按下面的 chown 命令修复后重试。
2. **迁移数据目录所有者**：1.x 以 root 运行，旧数据目录通常是 `root:root`、权限 `770`，`AutoPower` 无法读写。管理员执行：

   ```bash
   sudo chown -R AutoPower:AutoPower /vol1/@appdata/AutoPower
   ```

   - 路径以实际数据目录（`TRIM_PKGVAR`）为准；可用 `readlink -f /var/apps/AutoPower/var` 查看，或直接使用升级报错对话框/页面给出的实际路径。
   - 该命令只修改所有者，不会删除规则、节假日缓存或日志。**升级回调不会自动执行 chown**；若目录不可写，install/upgrade 回调会把修复命令写入 `TRIM_TEMP_LOGFILE` 并以非零退出，避免出现“升级成功但服务写不了数据”的假成功。
3. **重新部署 root 执行器**：管理员用上一节的部署命令重新部署一次。执行器 `install` 会停止、禁用并删除旧的 `autopoweron.service`/`autopoweroff.service`，安装 2.0 新单元。完成后刷新页面，确认执行器健康。
4. **检查规则**：旧配置会自动归一（`workday` → 周一至周五，`holiday` → 周六、周日，`smartSkip` 忽略）；按需为每条规则开启“法定节假日跳过”，点击“应用”保存。

> 2.0 包中已删除旧 `index.cgi`、`poweron.sh`、`poweroff.sh`、`upholiday.sh` 与旧 service 文件；旧 root 单元由执行器部署时清理。升级后请尽快重新部署执行器，以启用新的定时调度并清理旧单元。如需回退 1.x，请先执行执行器卸载命令，再安装 1.x 包。

### 2.x → 2.x

正常在应用中心升级即可；若新版本包含新的执行器，页面会提示“执行器需要更新”，管理员重新执行部署命令即可。数据目录权限一般无需再次迁移。

## 卸载与执行器卸载

### 卸载应用

在应用中心卸载 AutoPower，卸载向导会让你选择数据处理方式：

- **保留数据（推荐）**：保留规则、节假日缓存与日志；重装后安装回调会移除卸载标记，数据可恢复。
- **删除数据**：删除数据目录内的规则、节假日缓存与日志等全部数据。删除完成后目录中仅保留 `<数据目录>/.autopower-uninstalled` 标记——它是供仍安装的 root 执行器识别“应用已卸载”并停止调度、清除 RTC 闹钟的控制文件。确认执行器已卸载后，可手动删除整个数据目录。

无论选择哪种方式，卸载回调都会**先**原子写入 `.autopower-uninstalled` 标记，**再**处理数据；如果数据目录不可写导致标记无法创建，回调会给出 `chown` 修复提示并以非零退出（或提示先卸载执行器），避免在 root 执行器仍可能按旧规则关机的情况下“静默卸载”。

### 卸载 root 执行器

root 执行器独立于应用安装，**卸载应用不会自动卸载执行器**。管理员可在卸载应用**之前或之后**执行：

```bash
sudo /usr/bin/python3 -I /usr/local/lib/autopower/autopower_executor.py uninstall
```

该命令会停止/禁用并删除执行器的 systemd 单元与旧单元、清除 RTC 闹钟、删除 `/usr/local/lib/autopower` 与 `/var/lib/autopower`；**不会删除应用数据**（`TRIM_PKGVAR`）。

如果应用已卸载但执行器仍在：数据目录中的标记或缺失的配置会让执行器不再触发定时关机并清理 RTC，但它的 timer 仍会继续运行；建议尽快执行上面的卸载命令。

## 安全设计

- **最小权限**：`config/privilege` 使用 `run-as: package`，显式指定 `username`/`groupname` 为 `AutoPower`；`config/resource` 为 `{}`，不申请数据共享。Web 服务与生命周期脚本均由包用户运行，不执行 `sudo`、`systemctl`、`rtcwake`，也不修改系统目录。
- **进程管理只动自己的服务**：`cmd/main` 拒绝 root 或错误的运行用户；启动前校验数据目录可写；停止时只向 PID 文件指向、且经 `/proc/<pid>/cmdline` 与属主校验确认的 `autopower_server.py`（脚本路径与 `--socket` 都匹配）发送信号，校验失败时只清理陈旧 PID/Socket 文件，不误杀其他进程。它**不会**停止 root 执行器或操作 systemd 单元。
- **root 执行器隔离**：执行器只从 root 所有的 `/usr/local/lib/autopower` 运行；只执行固定的 `/sbin/poweroff`（或 `/usr/sbin/poweroff`）与 `rtcwake`，不执行配置里的任意命令、不经过 `PATH` 查找；配置文件严格校验并限制大小（配置 ≤ 128 KiB、节假日 ≤ 2 MiB），防符号链接；状态文件位于 `/var/lib/autopower`。应用包不包含旧 root 单元，旧单元引用的旧脚本已删除；旧单元由管理员部署执行器时清理。
- **网关认证**：所有 API 依赖 fnOS 网关注入的可信 Header 校验管理员身份，不信任请求体/查询参数中的身份；非管理员 403。静态文件只允许 `web-dir` 内普通文件并做路径校验；错误响应不泄漏堆栈。
- **迁移安全**：权限迁移只给出 `sudo chown` 提示，不自动更改属主；执行器卸载由管理员显式执行；卸载标记先写后删/留数据。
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

`cmd/main` 要求非 root、当前用户等于 `TRIM_USERNAME`（默认 `AutoPower`），并使用 `/usr/bin/python3` 与 `/proc`；请在 WSL/Linux 中用普通非 root 用户运行。WSL 默认的 root 用户会被明确拒绝（这是设计行为）。

可选环境变量（主要用于本地测试）：`AUTOPOWER_START_TIMEOUT`（启动就绪超时秒数，默认 15）、`AUTOPOWER_STOP_TIMEOUT`（停止等待秒数，默认 10）、`AUTOPOWER_LOG_MAX_BYTES`（`server.log` 轮转阈值，默认 2097152，即 2 MiB）。

```bash
# 在仓库根目录、非 root 的 WSL/Linux 用户下
export TRIM_APPDEST="$PWD/app"
export TRIM_PKGVAR="$(mktemp -d)"
export TRIM_USERNAME="$(id -un)" TRIM_GROUPNAME="$(id -gn)"

bash cmd/main start        # 启动并等待 socket 真正可连接
bash cmd/main status; echo "status=$?"   # 运行且就绪时为 0
bash cmd/main stop         # 仅停止自己的 Python 服务
bash cmd/main status; echo "status=$?"   # 停止后为 3
cat "$TRIM_PKGVAR/server.log"
```

回调脚本可在临时数据目录中验证（不涉及 root 操作）：

```bash
export TRIM_PKGVAR="$(mktemp -d)" TRIM_TEMP_LOGFILE="$(mktemp)"
export TRIM_USERNAME="$(id -un)" TRIM_GROUPNAME="$(id -gn)" TRIM_APPVER=2.0.0
bash cmd/install_callback
ls -la "$TRIM_PKGVAR"          # 应生成 deploy.log，且没有 .autopower-uninstalled
bash cmd/uninstall_callback    # 默认 wizard_data_action=keep：生成卸载标记并保留数据
wizard_data_action=delete bash cmd/uninstall_callback  # 向导字段以同名小写环境变量传入
```

> 卸载回调会先写 `.autopower-uninstalled`；即使选择 `delete`，该标记也会保留（其余数据被删除），以便仍安装的 root 执行器停止调度并清除 RTC。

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
| 用户可见错误 | `TRIM_TEMP_LOGFILE`：生命周期脚本失败时由 fnOS 展示的对话框内容，包含可复制的 `chown` 命令 |
| 执行器状态 | `/var/lib/autopower/status.json`：`lastTickAt`、`lastResult`、`warnings`、`nextOn`/`nextOff`、`rtcTarget` 等 |
| 执行器版本 | `/usr/local/lib/autopower/VERSION` |
| 执行器 systemd 日志 | `sudo journalctl -u autopower-rtc.service -u autopower-tick.service -u autopower-tick.timer -u autopower-tick.path --since today` |

常见问题：

- **页面提示“执行器尚未部署” / “执行器需要更新” / “检测到旧版 systemd 单元” / “执行器运行异常”，保存时返回 409**：复制页面告警区域的“部署 / 更新命令”，以管理员身份在 fnOS 终端执行；完成后点击“刷新”或“立即刷新”。升级或执行器版本变化后必须重新部署一次。
- **启动失败 / 页面打不开**：查看 `<数据目录>/server.log`（必要时也看 `server.log.1`）。确认数据目录属于 `AutoPower`，且 `app.sock` 未被其他进程占用；`cmd/main` 启动前会清理陈旧 PID/Socket，并校验 `/proc/<pid>/cmdline` 后才管理进程。`status` 只有在进程存活且 Socket 能真正连接时才返回运行中。
- **提示“运行时数据目录不可写”或“无法写入 PID/卸载标记”**：从 1.x 升级而来时，先执行报错中给出的命令（通常为 `sudo chown -R AutoPower:AutoPower <实际数据目录>`），再重试安装/升级/启动/卸载。不要用 `chmod 777` 代替。
- **提示“拒绝以 root 启动/停止”**：这是包用户保护。请通过 fnOS 应用中心启停应用，不要手动以 root 执行 `cmd/main`。
- **节假日数据告警**：当前年/下一年数据尚未就绪（新年度尚未发布或无法访问 jsDelivr/GitHub）。数据缺失期间按非节假日执行（fail-open）；网络恢复后 15 分钟内会自动重试，也可稍后刷新页面查看 `holiday` 状态。旧 `edf.json` 会自动迁移。
- **到点没有关机 / 没有开机**：依次确认规则已启用并点击“应用”、`executor.healthy` 为真、规则星期包含当天；若开启了“法定节假日跳过”且当天 `isOffDay=true`，当天会被跳过且不补执行。检查 `status.json` 的 `lastResult` 与 `warnings`。定时开机还依赖主板 BIOS 支持并开启 RTC 唤醒；RTC 写入失败会记入 `warnings`，不影响关机规则。
- **保存后提示“已保存，等待执行器同步…”（服务端消息为“规则已保存，等待执行器同步”）**：执行器 tick 每分钟执行一次，稍候即可同步；页面会自动轮询状态（最长约 60 秒），若仍未确认可点击“立即刷新”。若长时间未同步，检查执行器健康状态与 `status.json`。
- **卸载后仍会自动关机/设置 RTC 开机**：root 执行器仍安装着，请执行“卸载 root 执行器”的命令；无需重装应用。
- **应用中心提示未签名/无法安装**：CI 产物是 `--nosign` 未签名包；请使用开发者证书签名的包，或仅在测试环境安装未签名包。
