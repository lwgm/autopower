#!/bin/bash

# 脚本名称: index.cgi
# 　　版本: 1.0.0
# 　　作者: FNOSP/xieguanru
# 　协作者: FNOSP/MR_XIAOBO
# 创建日期: 2025-11-18
# 最后修改: 2025-11-19
# 　　描述: 这个脚本用于演示 Shell 脚本的各种注释方式
# 使用方式: 文件重命名，从 linux_shell_cgi_index.sh 改成 index.cgi,
# 　　　　　放置应用包 /ui 路径下，记得 chmod +x index.cgi 赋权
# 　许可证: MIT

# 【注意】修改你自己的静态文件根目录，以本应用为例：
BASE_PATH="/var/apps/AutoPower/target/www"
VAR_DIR="/var/apps/AutoPower/var"
# 1. 从 REQUEST_URI 里拿到 index.cgi 后面的路径
#    例如：/cgi/ThirdParty/App.Native.HelloFnosAppCenter/index.cgi/index.html?foo=bar
#    先去掉 ? 后面的 query string
URI_NO_QUERY="${REQUEST_URI%%\?*}"

# 默认值（如果没匹配到 index.cgi）
REL_PATH="/"

# 用 index.cgi 作为切割点，取后面的部分
case "$URI_NO_QUERY" in
    *index.cgi*)
        # 去掉前面所有直到 index.cgi 为止的内容，保留后面的
        # /cgi/ThirdParty/App.Native.HelloFnosAppCenter/index.cgi/index.html -> /index.html
        REL_PATH="${URI_NO_QUERY#*index.cgi}"
        ;;
esac

# 如果为空或只有 /，就默认 /index.html
if [ -z "$REL_PATH" ] || [ "$REL_PATH" = "/" ]; then
    REL_PATH="/index.html"
fi

# 拼出真实文件路径：basePath + /ui + index.cgi 后面的路径
TARGET_FILE="${BASE_PATH}${REL_PATH}"

# 简单防御：禁止 .. 越级访问
if echo "$TARGET_FILE" | grep -q '\.\.'; then
    echo "Status: 400 Bad Request"
    echo "Content-Type: text/plain; charset=utf-8"
    echo ""
    echo "Bad Request"
    exit 0
fi

# ============================================================
# 自定义路由逻辑：访问 /api/status 时触发
# ============================================================
if [ "$REL_PATH" = "/api/status" ]; then
    # 1. 设置 HTTP 响应头
    echo "Content-Type: application/json; charset=utf-8"
    echo "Cache-Control: no-cache"
    echo "" # 必须有一个空行，代表 Header 结束
    
    # 2. 执行你的逻辑，比如检查服务状态
    # 2. 检查服务状态（区分 运行中、已停止、不存在）
    # 先检查服务文件是否存在
    SERVICE_NAME1="autopoweron"
    SERVICE_PATH1="/etc/systemd/system/${SERVICE_NAME1}.service"

    SERVICE_NAME2="autopoweroff"
    SERVICE_PATH2="/etc/systemd/system/${SERVICE_NAME2}.service"

    # 1. 首先检查服务文件是否存在 (判断是否为 idle)
    if [ ! -f "$SERVICE_PATH1" ]||[ ! -f "$SERVICE_PATH2" ]; then
        # 场景 A: 服务文件不存在，判定为 idle
        SERVICE_STATUS="idle"
    else
        # 2. 服务文件存在，再检查运行状态
        # 使用 is-active 检查，比 show 快得多
        if systemctl is-active --quiet "$SERVICE_NAME1" || systemctl is-active --quiet "$SERVICE_NAME2"; then
            # 场景 B: 服务文件存在且正在运行
            SERVICE_STATUS="running"
        else
            # 场景 C: 服务文件存在但已停止 (或者 crash 了)
            SERVICE_STATUS="stopped"
        fi
    fi

    CURRENT_TIME=$(date "+%H:%M:%S")

    # 3. 输出结果（这里以 JSON 为例，方便 Vue 接收）
    echo "{\"status\": \"$SERVICE_STATUS\", \"time\": \"$CURRENT_TIME\", \"message\": \"这是来自 Shell 的逻辑\"}"
    
    # 4. 重点：执行完逻辑必须 exit 0，否则脚本会继续往下走去读文件
    exit 0
fi
# ============================================================

# ============================================================
# 自定义路由逻辑：访问 /api/reminfo 时触发
# ============================================================
if [ "$REL_PATH" = "/api/reminfo" ]; then
    # 1. 设置 HTTP 响应头
    echo "Content-Type: application/json; charset=utf-8"
    echo "Cache-Control: no-cache"
    echo "" # 必须有一个空行，代表 Header 结束
    
    # 2. 读取 setscheduler.json 文件
    SCHEDULER_FILE="${VAR_DIR}/setscheduler.json"
    ON_FILE="${VAR_DIR}/on"
    OFF_FILE="${VAR_DIR}/off"
    if [ -f "$ON_FILE" ]; then
        next_on_time=$(< "$ON_FILE")
    else
        next_on_time=""
    fi
    if [ -f "$OFF_FILE" ]; then
        next_off_time=$(< "$OFF_FILE")
    else
        next_off_time=""
    fi
    if [ -f "$SCHEDULER_FILE" ]; then
        json_data=$(cat "$SCHEDULER_FILE")
        json_data=$(echo "$json_data" | jq \
        --arg off "$next_off_time" \
        --arg on "$next_on_time" \
        '. + {next_off: $off, next_on: $on}')
        echo "$json_data"
    else
        echo "{\"enabled\": false, \"rules\": [], \"next_on\": \"$next_on_time\", \"next_off\": \"$next_off_time\"}"
    fi
    
    # 4. 执行完逻辑必须 exit 0，否则脚本会继续往下走去读文件
    exit 0
fi
# ============================================================

# ============================================================
# 自定义路由逻辑：访问 /api/setscheduler 时触发
# ============================================================
if [ "$REL_PATH" = "/api/setscheduler" ]; then
    # 1. 设置 HTTP 响应头
    echo "Content-Type: application/json; charset=utf-8"
    echo "Cache-Control: no-cache"
    echo "" # 必须有一个空行，代表 Header 结束
    
    SERVICE_NAME1="autopoweron"
    SERVICE_NAME2="autopoweroff"
    # 3. 读取 POST 请求体中的 JSON 数据
    REQUEST_BODY=$(cat)
    
    # 4. 验证 JSON 并保存到文件
    SCHEDULER_FILE="${VAR_DIR}/setscheduler.json"
    
    if echo "$REQUEST_BODY" | jq empty 2>/dev/null; then
        # JSON 有效，保存到文件
        echo "$REQUEST_BODY" > "$SCHEDULER_FILE"
        echo "{\"status\": \"ok\", \"message\": \"规则已保存\"}"
    else
        # JSON 无效
        echo "{\"status\": \"error\", \"message\": \"无效的 JSON 数据\"}"
    fi
    # 提取字段
    IS_ENABLED=$(echo "$REQUEST_BODY" | jq -r '.enabled // false')
    # 判断时加上双引号，当做字符串比对
    if [ "$IS_ENABLED" = "true" ]; then
        sudo systemctl enable --now autopoweron.service autopoweroff.service 2>/dev/null || true
        if systemctl is-active --quiet "$SERVICE_NAME1" || systemctl is-active --quiet "$SERVICE_NAME2"; then
            sudo systemctl restart autopoweron.service autopoweroff.service 2>/dev/null || true
        fi
    elif [ "$IS_ENABLED" = "false" ]; then
        sudo systemctl disable --now autopoweron.service autopoweroff.service --no-block 2>/dev/null || true
        sudo rtcwake -m disable 2>/dev/null || true
        sudo shutdown -c 2>/dev/null || true
        : > "${VAR_DIR}/on"
        : > "${VAR_DIR}/off"
    else
        :
    fi    
    # 5. 执行完逻辑必须 exit 0，否则脚本会继续往下走去读文件
    exit 0
fi
# ============================================================

# 2. 判断文件是否存在
if [ ! -f "$TARGET_FILE" ]; then
    echo "Status: 404 Not Found"
    echo "Content-Type: text/plain; charset=utf-8"
    echo ""
    echo "404 Not Found: ${REL_PATH}"
    exit 0
fi

# 3. 根据扩展名简单判断 Content-Type
ext="${TARGET_FILE##*.}"
case "$ext" in
    html|htm)
        mime="text/html; charset=utf-8"
        ;;
    css)
        mime="text/css; charset=utf-8"
        ;;
    js)
        mime="application/javascript; charset=utf-8"
        ;;
    jpg|jpeg)
        mime="image/jpeg"
        ;;
    png)
        mime="image/png"
        ;;
    gif)
        mime="image/gif"
        ;;
    svg)
        mime="image/svg+xml"
        ;;
    txt|log)
        mime="text/plain; charset=utf-8"
        ;;
    *)
        mime="application/octet-stream"
        ;;
esac


# 4. 输出头 + 文件内容
echo "Content-Type: $mime"
echo ""

cat "$TARGET_FILE"