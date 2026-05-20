#!/bin/bash

# --- 配置区 ---
# 存放 JSON 的基础目录，你可以根据实际情况修改
BASE_DIR="${TRIM_PKGVAR}"
# 备份目标路径
DEST_PATH="${TRIM_PKGVAR}/edf.json"
# 当前年份
CURRENT_YEAR=$(date +%Y)
# 目标文件名
TARGET_JSON="${CURRENT_YEAR}.json"
# 下载地址
URL="https://fastly.jsdelivr.net/gh/NateScarlet/holiday-cn@master/${TARGET_JSON}"

# 确保基础目录存在


# 切换到工作目录
cd "$BASE_DIR" || exit 1

# --- 逻辑处理 ---

# 1. 检查是否存在非本年份的 json 文件（即年份变了，删除旧的）
# 查找目录下所有格式为 20xx.json 的文件，如果不是当前年份则删除
ls 20*.json 2>/dev/null | grep -v "$TARGET_JSON" | xargs rm -f

# 2. 如果当前年份的 JSON 不存在，则获取新的
if [ ! -f "$TARGET_JSON" ]; then
    echo "[$(date)] 正在获取 ${CURRENT_YEAR} 年节假日数据..."
    curl -s -O "$URL"
    
    # 检查下载是否成功（文件是否非空且存在）
    if [ ! -s "$TARGET_JSON" ]; then
        echo "[$(date)] 错误：下载失败或文件为空，请检查网络或 URL。"
        rm -f "$TARGET_JSON" # 删除空文件或错误文件
        exit 1
    fi
    # 3. 向指定目录复制一份并重命名
    # 确保目标目录存在
    DEST_DIR=$(dirname "$DEST_PATH")
    if [ ! -d "$DEST_DIR" ]; then
        # 如果没有权限创建 /abc，请确保以 sudo 运行或手动创建
        mkdir -p "$DEST_DIR" 2>/dev/null
    fi

    cp -f "$TARGET_JSON" "$DEST_PATH"

    if [ $? -eq 0 ]; then
        echo "[$(date)] 已同步至: $DEST_PATH"
    else
        echo "[$(date)] 错误：复制到 $DEST_PATH 失败，请检查权限。"
    fi
else
    echo "[$(date)] ${TARGET_JSON} 已存在，跳过下载。"
    if [ ! -f "$DEST_PATH" ]; then
        cp -f "$TARGET_JSON" "$DEST_PATH"
        echo "[$(date)] 检测到目标备份丢失，已重新同步。"
    fi
fi

