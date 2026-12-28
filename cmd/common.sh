#!/bin/bash
# AutoPower shared lifecycle helpers.
#
# fnOS runs AutoPower's lifecycle scripts as root (config/privilege run-as=root)
# so that install/upgrade can automatically install and update the fixed-action
# root executor.  The long-running Web service is NEVER kept as root: cmd/main
# drops it to the package user (AutoPower) before starting Python.
#
# Only functions that explicitly say so perform privileged operations; they
# return non-zero when called without root and must never be used from the Web
# process.

ap_pkg_user() {
    printf '%s' "${TRIM_USERNAME:-AutoPower}"
}

ap_pkg_group() {
    printf '%s' "${TRIM_GROUPNAME:-$(ap_pkg_user)}"
}

ap_uid_of() {
    id -u "$1" 2>/dev/null
}

ap_gid_of() {
    id -g "$1" 2>/dev/null
}

ap_is_root() {
    [ "$(id -u 2>/dev/null || echo '')" = "0" ]
}

ap_real_path() {
    readlink -f -- "$1" 2>/dev/null || true
}

ap_append_log() {
    local log_file="$1" message="$2"
    if [ -n "$log_file" ]; then
        { printf '%s - %s\n' "$(date '+%Y-%m-%d %H:%M:%S')" "$message" >>"$log_file"; } 2>/dev/null || true
    fi
}

# Create/refresh runtime ownership and permissions (root only).
#
# * TRIM_PKGVAR is owned recursively by the package user, because the Web
#   service (dropped to AutoPower) reads/writes config, holiday cache and logs.
# * Application code under TRIM_APPDEST stays root-owned, so the non-root Web
#   process can never modify code that root lifecycle/executor will run.
# * Only the target directory itself gets group write, with the sticky bit, so
#   AutoPower can create/remove app.sock (owned by AutoPower) but cannot delete
#   or rename root-owned application files/directories.
ap_fix_runtime_permissions() {
    local pkg_user pkg_group app_dir var_dir app_real var_real sub
    pkg_user="$(ap_pkg_user)"
    pkg_group="$(ap_pkg_group)"
    app_dir="${TRIM_APPDEST:-}"
    var_dir="${TRIM_PKGVAR:-}"

    ap_is_root || return 1
    [ -n "$pkg_user" ] && [ -n "$pkg_group" ] || return 1
    ap_uid_of "$pkg_user" >/dev/null 2>&1 || return 1
    [ -n "$app_dir" ] && [ -d "$app_dir" ] || return 1
    [ -n "$var_dir" ] || return 1

    mkdir -p -- "$var_dir" 2>/dev/null || return 1
    var_real="$(ap_real_path "$var_dir")"
    [ -n "$var_real" ] && [ -d "$var_real" ] || return 1
    chown -R -- "$pkg_user:$pkg_group" "$var_real" 2>/dev/null || return 1

    app_real="$(ap_real_path "$app_dir")"
    [ -n "$app_real" ] && [ -d "$app_real" ] || return 1
    for sub in server www ui config; do
        if [ -d "$app_real/$sub" ] && [ ! -L "$app_real/$sub" ]; then
            chown -R -- root:root "$app_real/$sub" 2>/dev/null || return 1
            chmod -R go-w "$app_real/$sub" 2>/dev/null || return 1
        elif [ -f "$app_real/$sub" ] && [ ! -L "$app_real/$sub" ]; then
            chown -- root:root "$app_real/$sub" 2>/dev/null || return 1
            chmod go-w "$app_real/$sub" 2>/dev/null || return 1
        fi
    done
    chown -- root:"$pkg_group" "$app_real" 2>/dev/null || return 1
    chmod 1770 "$app_real" 2>/dev/null || return 1
    return 0
}

# Install/update the root-owned executor and its systemd units (root only).
#
# The executor is always copied into root-owned /usr/local/lib/autopower and
# invoked from there with `python3 -I`; root never executes code directly from
# the application target directory.
ap_deploy_executor() {
    local log_file="${1:-}"
    local app_dir app_real var_real lib_dir output
    app_dir="${TRIM_APPDEST:-}"
    lib_dir="/usr/local/lib/autopower"

    ap_is_root || return 2
    if [ "${AUTOPOWER_SKIP_EXECUTOR:-0}" = "1" ]; then
        ap_append_log "$log_file" "NOTICE: AUTOPOWER_SKIP_EXECUTOR=1; executor deployment skipped (local development only)"
        return 0
    fi
    app_real="$(ap_real_path "$app_dir")"
    var_real="$(ap_real_path "${TRIM_PKGVAR:-}")"
    [ -n "$app_real" ] && [ -d "$app_real" ] || return 1
    [ -n "$var_real" ] && [ -d "$var_real" ] || return 1

    # Root must only copy root-owned source files into the root executor dir.
    if [ ! -f "$app_real/server/autopower_core.py" ] || [ ! -f "$app_real/server/autopower_executor.py" ]; then
        ap_append_log "$log_file" "ERROR: executor source files missing under $app_real/server"
        return 1
    fi
    if [ "$(stat -c '%u' "$app_real/server/autopower_core.py" 2>/dev/null)" != "0" ] \
        || [ "$(stat -c '%u' "$app_real/server/autopower_executor.py" 2>/dev/null)" != "0" ]; then
        ap_append_log "$log_file" "ERROR: executor source files are not root-owned; refusing to install"
        return 1
    fi

    if ! output="$(/usr/bin/install -d -m 0755 "$lib_dir" 2>&1 \
        && /usr/bin/install -m 0644 "$app_real/server/autopower_core.py" "$app_real/server/autopower_executor.py" "$lib_dir/" 2>&1 \
        && /usr/bin/python3 -I "$lib_dir/autopower_executor.py" install --var-dir "$var_real" 2>&1)"; then
        ap_append_log "$log_file" "ERROR: executor deployment failed: $output"
        return 1
    fi
    ap_append_log "$log_file" "executor deployed (var-dir=$var_real): $output"
    return 0
}

# Stop/remove the root executor, its units and the RTC alarm (root only).
ap_uninstall_executor() {
    local log_file="${1:-}"
    local lib_dir="/usr/local/lib/autopower" output

    ap_is_root || return 2
    if [ "${AUTOPOWER_SKIP_EXECUTOR:-0}" = "1" ]; then
        ap_append_log "$log_file" "NOTICE: AUTOPOWER_SKIP_EXECUTOR=1; executor uninstall skipped (local development only)"
        return 0
    fi
    if [ ! -f "$lib_dir/autopower_executor.py" ]; then
        ap_append_log "$log_file" "executor not installed; nothing to uninstall"
        return 0
    fi
    if ! output="$(/usr/bin/python3 -I "$lib_dir/autopower_executor.py" uninstall 2>&1)"; then
        ap_append_log "$log_file" "ERROR: executor uninstall failed: $output"
        return 1
    fi
    ap_append_log "$log_file" "executor uninstalled: $output"
    return 0
}

# Remove the "uninstalled" marker, if present.  Returns 2 if the marker path is
# a real directory (unsafe); 1 on removal failure; 0 otherwise.
ap_remove_uninstall_marker() {
    local var_dir="$1" marker="${1}/.autopower-uninstalled"
    if [ -e "$marker" ] || [ -L "$marker" ]; then
        if [ -d "$marker" ] && [ ! -L "$marker" ]; then
            return 2
        fi
        rm -f -- "$marker" 2>/dev/null || return 1
    fi
    return 0
}

# Atomically create the "uninstalled" marker so a still-installed executor
# stops scheduling and clears the RTC alarm.  Returns 0 on success.
ap_create_uninstall_marker() {
    local var_dir="$1" marker="${1}/.autopower-uninstalled" tmp
    [ -n "$var_dir" ] || return 1
    if [ -d "$marker" ] && [ ! -L "$marker" ]; then
        return 2
    fi
    mkdir -p -- "$var_dir" 2>/dev/null || return 1
    tmp="${marker}.tmp.$$"
    if printf 'uninstalled_at=%s\n' "$(date '+%Y-%m-%d %H:%M:%S')" >"$tmp" 2>/dev/null \
        && mv -f -- "$tmp" "$marker" 2>/dev/null; then
        # Best-effort immediate notification (path unit watches .autopower-sync).
        if [ -d "${var_dir}/.autopower-sync" ]; then
            printf 'marker\n' >>"${var_dir}/.autopower-sync/trigger" 2>/dev/null || true
        fi
        return 0
    fi
    rm -f -- "$tmp" 2>/dev/null || true
    return 1
}
