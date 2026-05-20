#!/bin/bash

################################################################################
# RTC 定时开机预约脚本 (修正版)
################################################################################

# --- 1. 路径修复 ---
# 建议手动写死或者通过 dirname 获取，确保脚本能找到 abc.json
VAR_DIR="/var/apps/AutoPower/var"
CONFIG_JSON="${VAR_DIR}/setscheduler.json"
HOLIDAY_JSON="${VAR_DIR}/edf.json"
LOG_FILE="${VAR_DIR}/running.log"

# 获取当前时间戳
now_ts=$(date +%s)

# 获取日期属性函数
# get_day_type() {
#     local check_date=$1
#     local week_num=$(date -d "$check_date" +%u)
    
#     # 检查 edf.json (必须安装了 jq)
#     local is_off=$(jq -r ".days[] | select(.date == \"$check_date\") | .isOffDay" "$HOLIDAY_JSON" 2>/dev/null)

#     if [ "$is_off" == "true" ]; then
#         echo "holiday"
#     elif [ "$is_off" == "false" ]; then
#         echo "workday"
#     else
#         [ "$week_num" -le 5 ] && echo "workday" || echo "holiday"
#     fi
# }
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
# 查找未来 7 天
for i in {0..7}; do
    target_date=$(date -d "+$i day" +%F)
    target_week_num=$(date -d "+$i day" +%u)
    day_attr=$(get_day_type "$target_date")

    # --- 2. JQ 解析修复：添加 .rules 层级，匹配 ON 动作 ---
    # config=$(jq -c ".rules | ( .[] | select((.dayType|tostring) == \"$target_week_num\" and .powerAction == \"ON\") ) // ( .[] | select(.dayType == \"$day_attr\" and .powerAction == \"ON\") )" "$CONFIG_JSON" 2>/dev/null | head -n 1)
    # 修改后的解析逻辑：使用 index() 或 any() 来检查数组中是否包含目标值
    config=$(jq -c ".rules | .[] | 
        select(
            ( (.dayType | if type == \"array\" then index(\"$target_week_num\") != null else . == \"$target_week_num\" end) or 
            (.dayType | if type == \"array\" then index(\"$day_attr\") != null else . == \"$day_attr\" end) )
            and .powerAction == \"ON\"
        )" "$CONFIG_JSON" 2>/dev/null | head -n 1)
    if [ -n "$config" ] && [ "$config" != "null" ]; then
        h=$(echo "$config" | jq -r '.hour')
        m=$(echo "$config" | jq -r '.minute')
        
        # 强制按十进制转换
        h_fixed=$(printf "%02d" $((10#$h)))
        m_fixed=$(printf "%02d" $((10#$m)))
        
        target_ts=$(date -d "$target_date $h_fixed:$m_fixed:00" +%s)

        if [ "$target_ts" -gt "$now_ts" ]; then
            NEXT_BOOT_TIME=$target_ts
            NEXT_BOOT_STR="$target_date $h_fixed:$m_fixed:00"
            break
        fi
    fi
done

# --- 3. 结果判断与执行 ---
if [ -n "$NEXT_BOOT_TIME" ]; then
    # 开始重定向日志
    exec >> "$LOG_FILE" 2>&1
    
    TARGET_UNIX=$NEXT_BOOT_TIME 
    READABLE_TIME=$NEXT_BOOT_STR
    RTC_FILE="/proc/driver/rtc"

    # 执行设置：rtcwake 使用 Unix 时间戳设置硬件闹钟
    rtcwake -m no -l -t "$TARGET_UNIX"

    echo "---------------------------------------"
    echo "[$(date "+%Y-%m-%d %H:%M:%S")] 当前系统时间: $(date "+%Y-%m-%d %H:%M:%S")"
    echo "[$(date "+%Y-%m-%d %H:%M:%S")] 策略来源: 自动匹配开机规则 (ON)" 
    echo "[$(date "+%Y-%m-%d %H:%M:%S")] 最终预约开机时间: $READABLE_TIME" 

    # 验证硬件闹钟状态
    if [ -f "$RTC_FILE" ]; then
        if grep -q "alarm_IRQ.*yes" "$RTC_FILE"; then
            echo "[$(date "+%Y-%m-%d %H:%M:%S")] 检查结果: [ 成功 ] - 闹钟已写入 RTC"
        else
            echo "[$(date "+%Y-%m-%d %H:%M:%S")] 检查结果: [ 失败 ] - RTC 未响应闹钟设置"
        fi
    fi
    echo "---------------------------------------"
    echo "$NEXT_BOOT_STR" > "${VAR_DIR}/on"
else
    echo "[$(date "+%Y-%m-%d %H:%M:%S")] 未找到符合条件的未来开机时间规则"
    : > "${VAR_DIR}/on"
    exit 1
fi