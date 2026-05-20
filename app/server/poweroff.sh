#!/bin/bash

# --- 1. 修复路径变量 (删掉末尾多余的文件名) ---
VAR_DIR="/var/apps/AutoPower/var"
CONFIG_JSON="${VAR_DIR}/setscheduler.json"
HOLIDAY_JSON="${VAR_DIR}/edf.json"
LOG_FILE="${VAR_DIR}/running.log"

now_ts=$(date +%s)

get_day_type() {
    local check_date=$1
    local week_num=$(date -d "$check_date" +%u)
    local smart_skip=$(jq -r '.smartSkip // false' "$CONFIG_JSON")
    if [ "$smart_skip" == "true" ]; then
        local is_off=$(jq -r ".days[] | select(.date == \"$check_date\") | .isOffDay" "$HOLIDAY_JSON" 2>/dev/null)
        if [ "$is_off" == "true" ]; then echo "holiday"
        elif [ "$is_off" == "false" ]; then echo "workday"
        else [ "$week_num" -le 5 ] && echo "workday" || echo "holiday"; fi
    else
        # 固定模式：只看周几，1-5是workday，6-7是holiday
        [ "$week_num" -le 5 ] && echo "workday" || echo "holiday"
    fi    
}

for i in {0..7}; do
    target_date=$(date -d "+$i day" +%F)
    target_week_num=$(date -d "+$i day" +%u)
    day_attr=$(get_day_type "$target_date")

    # --- 2. 修复 JQ 解析路径 (添加 .rules 字段并兼容字符串) ---
    # config=$(jq -c ".rules | ( .[] | select((.dayType|tostring) == \"$target_week_num\" and .powerAction == \"OFF\") ) // ( .[] | select(.dayType == \"$day_attr\" and .powerAction == \"OFF\") )" "$CONFIG_JSON" 2>/dev/null | head -n 1)
    # 修改后的解析逻辑：使用 index() 或 any() 来检查数组中是否包含目标值
    config=$(jq -c ".rules | .[] | 
        select(
            ( (.dayType | if type == \"array\" then index(\"$target_week_num\") != null else . == \"$target_week_num\" end) or 
            (.dayType | if type == \"array\" then index(\"$day_attr\") != null else . == \"$day_attr\" end) )
            and .powerAction == \"OFF\"
        )" "$CONFIG_JSON" 2>/dev/null | head -n 1)
    if [ -n "$config" ] && [ "$config" != "null" ]; then
        h=$(echo "$config" | jq -r '.hour')
        m=$(echo "$config" | jq -r '.minute')
        target_ts=$(date -d "$target_date $h:$m:00" +%s)

        if [ "$target_ts" -gt "$now_ts" ]; then
            NEXT_BOOT_TIME=$target_ts
            NEXT_BOOT_STR="$target_date $h:$m:00"
            # 提取出 HH:MM 给 shutdown 命令使用
            FINAL_TIME_HHMM=$(printf "%02d:%02d" $((10#$h)) $((10#$m)))
            break
        fi
    fi
done

if [ -n "$NEXT_BOOT_TIME" ]; then
    echo "NEXT_BOOT_TIME=$NEXT_BOOT_TIME"
    echo "NEXT_BOOT_STR=$NEXT_BOOT_STR"
    echo "$NEXT_BOOT_STR" > "${VAR_DIR}/off"
else
    : > "${VAR_DIR}/off"
    echo "未找到匹配的关机时间"
    exit 0
fi

# --- 3. 修复执行逻辑 (使用 HH:MM 格式) ---
SHUTDOWN_BIN="/sbin/shutdown"
DATE_BIN="/usr/bin/date"

exec >> "$LOG_FILE" 2>&1
echo "---------------------------------------"
echo "[$(date)] 当前时间: $($DATE_BIN "+%Y-%m-%d %H:%M:%S")"
echo "[$(date)] 正在触发定时预约关机流程..."

$SHUTDOWN_BIN -c 2>/dev/null  

# 重要：shutdown -h 必须接受 HH:MM 格式，比如 22:10
$SHUTDOWN_BIN --no-wall -h "$FINAL_TIME_HHMM" "系统预约于 $FINAL_TIME_HHMM 关机，请保存工作。"

echo "[$(date)] 关机指令已发出，预约时间为: $FINAL_TIME_HHMM"
echo "---------------------------------------"