# OpenResty with ledge's Lua dependencies, pinned as in craft-nginx-base.
# Ledge itself is not installed: perf/docker-compose.yml mounts this
# checkout's lib/ so local edits are what gets tested.
FROM openresty/openresty:1.31.1.1-alpine-fat

RUN apk add --no-cache zlib-dev && \
    luarocks install lua-resty-http 0.15 && \
    luarocks install lua-resty-redis-connector 0.10 && \
    luarocks install lua-resty-cookie 0.1.0 && \
    luarocks install lua-ffi-zlib 0.5
