#!/bin/sh
set -eu

rm -f /etc/nginx/conf.d/default.conf
enabled="${ARIA2DECK_TLS_ENABLED:-false}"
case "${enabled}" in
    false)
        rm -f /etc/nginx/conf.d/https.conf
        ;;
    true)
        missing=""
        [ -n "${ARIA2DECK_DOMAIN:-}" ] || missing="${missing} ARIA2DECK_DOMAIN"
        [ -n "${ARIA2DECK_TLS_CERT_FILE:-}" ] || missing="${missing} ARIA2DECK_TLS_CERT_FILE"
        [ -n "${ARIA2DECK_TLS_KEY_FILE:-}" ] || missing="${missing} ARIA2DECK_TLS_KEY_FILE"
        if [ -n "${missing}" ]; then
            echo "TLS 配置缺少必填项:${missing}" >&2
            exit 1
        fi
        if [ ! -r /etc/nginx/tls/cert.pem ] || [ ! -r /etc/nginx/tls/key.pem ]; then
            echo "TLS 证书或私钥不可读，请检查 ARIA2DECK_TLS_CERT_FILE 和 ARIA2DECK_TLS_KEY_FILE；网关以 UID/GID 1000 运行，私钥需 chown 1000:1000" >&2
            exit 1
        fi
        key_mode="$(stat -c '%a' /etc/nginx/tls/key.pem)"
        case "${key_mode}" in
            400|600)
                ;;
            *)
                echo "TLS 私钥权限必须是 0400 或 0600，请调整 ARIA2DECK_TLS_KEY_FILE 权限" >&2
                exit 1
                ;;
        esac
        rm -f /etc/nginx/conf.d/http.conf
        ;;
    *)
        echo "ARIA2DECK_TLS_ENABLED 必须设置为 true 或 false" >&2
        exit 1
        ;;
esac

listen_port="${ARIA2DECK_LISTEN_PORT:-80}"
case "${listen_port}" in
    ''|*[!0-9]*)
        echo "ARIA2DECK_LISTEN_PORT 必须是数字端口" >&2
        exit 1
        ;;
esac
if [ "${listen_port}" -lt 1 ] || [ "${listen_port}" -gt 65535 ]; then
    echo "ARIA2DECK_LISTEN_PORT 必须介于 1 和 65535 之间" >&2
    exit 1
fi

validate_limit() {
    name="$1"
    value="$2"
    case "${value}" in
        ''|*[!0-9]*)
            echo "${name} 必须是 0 到 1000 的整数" >&2
            exit 1
            ;;
    esac
    if [ "${value}" -gt 1000 ]; then
        echo "${name} 必须是 0 到 1000 的整数" >&2
        exit 1
    fi
}

validate_limit ARIA2DECK_NGINX_TOTAL_CONNECTIONS "${ARIA2DECK_NGINX_TOTAL_CONNECTIONS:-100}"
validate_limit ARIA2DECK_NGINX_PER_LINK_CONNECTIONS "${ARIA2DECK_NGINX_PER_LINK_CONNECTIONS:-8}"
validate_limit ARIA2DECK_NGINX_PER_IP_CONNECTIONS "${ARIA2DECK_NGINX_PER_IP_CONNECTIONS:-16}"
validate_limit ARIA2DECK_NGINX_ANONYMOUS_TOTAL_CONNECTIONS "${ARIA2DECK_NGINX_ANONYMOUS_TOTAL_CONNECTIONS:-40}"
validate_limit ARIA2DECK_NGINX_ANONYMOUS_PER_IP_CONNECTIONS "${ARIA2DECK_NGINX_ANONYMOUS_PER_IP_CONNECTIONS:-4}"
validate_limit ARIA2DECK_NGINX_ANONYMOUS_PER_FILE_CONNECTIONS "${ARIA2DECK_NGINX_ANONYMOUS_PER_FILE_CONNECTIONS:-2}"

rule_or_empty() {
    zone="$1"
    value="$2"
    if [ "${value}" -eq 0 ]; then
        printf ''
    else
        printf 'limit_conn %s %s;' "${zone}" "${value}"
    fi
}

ARIA2DECK_NGINX_TOTAL_RULE="$(rule_or_empty download_total "${ARIA2DECK_NGINX_TOTAL_CONNECTIONS:-100}")"
ARIA2DECK_NGINX_PER_LINK_RULE="$(rule_or_empty download_user "${ARIA2DECK_NGINX_PER_LINK_CONNECTIONS:-8}")"
ARIA2DECK_NGINX_PER_IP_RULE="$(rule_or_empty download_ip "${ARIA2DECK_NGINX_PER_IP_CONNECTIONS:-16}")"
ARIA2DECK_NGINX_ANONYMOUS_PER_IP_RULE="$(rule_or_empty anonymous_ip "${ARIA2DECK_NGINX_ANONYMOUS_PER_IP_CONNECTIONS:-4}")"
ARIA2DECK_NGINX_ANONYMOUS_PER_FILE_RULE="$(rule_or_empty anonymous_file "${ARIA2DECK_NGINX_ANONYMOUS_PER_FILE_CONNECTIONS:-2}")"
if [ "${ARIA2DECK_NGINX_ANONYMOUS_TOTAL_CONNECTIONS:-40}" -eq 0 ]; then
    ARIA2DECK_NGINX_ANONYMOUS_TOTAL_RULE='return 429;'
else
    ARIA2DECK_NGINX_ANONYMOUS_TOTAL_RULE="limit_conn anonymous_total ${ARIA2DECK_NGINX_ANONYMOUS_TOTAL_CONNECTIONS:-40};"
fi
export ARIA2DECK_NGINX_TOTAL_RULE ARIA2DECK_NGINX_PER_LINK_RULE ARIA2DECK_NGINX_PER_IP_RULE
export ARIA2DECK_NGINX_ANONYMOUS_TOTAL_RULE ARIA2DECK_NGINX_ANONYMOUS_PER_IP_RULE ARIA2DECK_NGINX_ANONYMOUS_PER_FILE_RULE

content_dir="${ARIA2DECK_DOWNLOAD_DIR:-/app/backend/downloads}"
if [ ! -d "${content_dir}" ]; then
    echo "ARIA2DECK_DOWNLOAD_DIR 指向的内容目录不存在" >&2
    exit 1
fi
# 入口脚本与 Nginx worker 同 UID，直接以当前用户检查读写权限
if [ ! -r "${content_dir}" ] || [ ! -x "${content_dir}" ]; then
    echo "ARIA2DECK_DOWNLOAD_DIR 必须允许 UID/GID 1000 读取和进入" >&2
    exit 1
fi

mkdir -p /etc/nginx/aria2deck
temporary=/etc/nginx/aria2deck/download-locations.conf.tmp
variables='$ARIA2DECK_NGINX_PER_LINK_RULE $ARIA2DECK_NGINX_PER_IP_RULE $ARIA2DECK_NGINX_TOTAL_RULE $ARIA2DECK_NGINX_ANONYMOUS_TOTAL_RULE $ARIA2DECK_NGINX_ANONYMOUS_PER_IP_RULE $ARIA2DECK_NGINX_ANONYMOUS_PER_FILE_RULE'
envsubst "${variables}" < /etc/nginx/templates/shared/download-locations.conf.template > "${temporary}"
mv "${temporary}" /etc/nginx/aria2deck/download-locations.conf
nginx -t
if [ -d /var/log/monitoring/nginx ]; then
    chmod 0700 /var/log/monitoring/nginx
    # 监控日志每 5 分钟按大小轮转（10 MiB、保留 3 份）；状态文件放在可写的 /tmp
    (
        while :; do
            /usr/sbin/logrotate -s /tmp/logrotate.status /etc/logrotate.d/monitoring.conf || true
            sleep 300
        done
    ) &
fi
