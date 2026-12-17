-- craft-helm-chart's redis-backup-lua.conf (staticBackup), enabled with
-- STATIC_BACKUP=1. It copies every cacheable origin response into the same
-- Dragonfly as an "sbackup:" key, so it adds both nginx and Dragonfly memory.
local cfg = require("perf_config")

local _M = {}


function _M.body_filter()
    if not cfg.static_backup then return end
    -- As in production: string concatenation per chunk.
    ngx.ctx.buffered = (ngx.ctx.buffered or "") .. ngx.arg[1]
    if ngx.arg[2] then
        ngx.var.resp_body = ngx.ctx.buffered
    end
end


local function send_to_redis(_, key, body)
    local redis = require("resty.redis")
    local red = redis:new()
    red:set_timeout(1000)
    local ok, err = red:connect(cfg.redis_host, cfg.redis_port)
    if not ok then
        ngx.log(ngx.ERR, err)
        return
    end
    red:select(cfg.redis_db)
    ok, err = red:set(key, body)
    if not ok then
        ngx.log(ngx.ERR, err)
        return
    end
    red:expire(key, 60 * 30)
    red:sadd("sbackup:recentlyupdated", key)
    red:set_keepalive(10000, 5)
end


function _M.log()
    if not cfg.static_backup then return end
    if tonumber(ngx.var.status) >= 300 then return end
    if ngx.var.request_method ~= "GET" then return end

    local key = "sbackup:" .. ngx.var.host .. ngx.var.request_uri .. ":" ..
        (ngx.var.http_x_requested_with or "")
    ngx.timer.at(1, send_to_redis, key, ngx.var.resp_body)
end


return _M
