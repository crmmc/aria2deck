FROM nginx:1.30.7-alpine@sha256:caf4e1e032a20f9c3c5e28fc7f25ffd768ad8677b4975c54193075997b3a97e3

# 网关与应用同 UID/GID 1000：官方入口脚本需要写 conf.d、缓存与日志目录。
# logrotate 接管监控日志轮转，busybox syslogd 需要 root 才能创建 /dev/log，不再使用。
RUN apk add --no-cache logrotate \
    && mkdir -p /var/cache/nginx \
    && chown -R 1000:1000 /etc/nginx /var/cache/nginx /var/log/nginx

USER 1000:1000
