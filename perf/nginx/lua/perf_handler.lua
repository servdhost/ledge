-- The production @php location's content_by_lua_block, from craft-helm-chart's
-- ledge-php-upstream-blocks.conf, with its template values filled in as for
-- dim-platform:
--   staticCache.ttl      = CACHE_TTL: "origin" (dim-platform), or seconds
--                          (minutes in the chart) to override the origin's
--   staticCache.includeGet = INCLUDE_GET (dim-platform: false), queryFilter = ""
--   staticCache.edgeCaching = false, varyOnCountry = false
--   staticCache.cacheErrorsTtl = CACHE_ERRORS_TTL
--   enableEsi            = ESI_ENABLED
local cfg = require("perf_config")

local ngx_var = ngx.var
local ngx_req = ngx.req
local ngx_log = ngx.log
local ngx_ERR = ngx.ERR
local str_lower = string.lower
local str_match = string.match

local _M = {}


local function get_requested_with_header()
    if str_lower(tostring(ngx_var.http_x_requested_with)) == "xmlhttprequest" then
        return "XMLHttpRequest"
    else
        return ""
    end
end

local function get_forwarded_proto_header()
    return ngx_var.http_x_forwarded_proto or ""
end

local function get_forwarded_host_header()
    return ngx_var.http_x_forwarded_host or ""
end


function _M.run()
    local ua = ngx_req.get_headers()["User-Agent"]
    if ua == nil or not str_match(ua, "ledge_revalidate") then
        -- Prevent external clients determining the cachability
        ngx_req.set_header("pragma", "")
        ngx_req.set_header("cache-control", "")
    end

    local original_method = ngx_req.get_method()
    if original_method == "HEAD" then
        ngx_req.set_method(ngx.HTTP_GET)
    end

    local handler = require("ledge").create_handler({
        upstream_host = "127.0.0.1",
        upstream_port = 8081,
        upstream_read_timeout = 125000,
        enable_collapsed_forwarding = true,
        collapsed_forwarding_window = 20000,
        visible_hostname = "servd-static-cache",
        cache_key_spec = cfg.include_get and { "host", "uri", "args" }
            or { "host", "uri" },
        advertise_ledge = false,
        esi_enabled = cfg.esi_enabled,
        buffer_size = cfg.buffer_size,
        storage_driver_config = {
            max_size = cfg.max_size,
            redis_connector_params = {
                url = cfg.redis_url,
                connect_timeout = 1000,
            },
        },
    })

    handler:bind("before_vary_selection", function(vary_key)
        if cfg.cache_ttl ~= "origin" then
            -- Discard anything the origin's Vary header populated here
            for k in pairs(vary_key) do
                vary_key[k] = nil
            end
        end
        vary_key["X-Requested-With"] = get_requested_with_header()
        vary_key["X-Forwarded-Proto"] = get_forwarded_proto_header()
        vary_key["X-Forwarded-Host"] = get_forwarded_host_header()
    end)

    handler:bind("before_save_revalidation_data", function(_, headers)
        headers["X-Requested-With"] = get_requested_with_header()
        headers["X-Forwarded-Proto"] = get_forwarded_proto_header()
        headers["X-Forwarded-Host"] = get_forwarded_host_header()
    end)

    handler:bind("before_esi_include_request", function(params)
        for k, v in pairs(ngx_req.get_headers()) do
            if k ~= "accept" and k ~= "accept-encoding" then
                local header_value
                if type(v) == "table" then
                    header_value = v[1] or ""
                else
                    header_value = v or ""
                end
                if k == "user-agent" then
                    params.headers[k] = header_value .. " ledge_esi"
                else
                    params.headers[k] = header_value
                end
            end
        end
        params.headers["X-Servd-Cache"] = "1"
    end)

    handler:bind("before_upstream_request", function(req_params)
        req_params.headers["X-Servd-Cache"] = "1"
    end)

    handler:bind("after_upstream_request", function(res)
        res.header["cache-control-backup"] = res.header["Cache-Control"]
        res.header["Pragma"] = ""

        if res.status >= 400 then
            local error_ttl = cfg.cache_errors_ttl
            if error_ttl > 0 then
                res.header["Cache-Control"] = "max-age=" .. error_ttl ..
                    ", s-maxage=" .. error_ttl ..
                    ", stale-while-revalidate=" .. error_ttl * 2 ..
                    ", stale-if-error=" .. error_ttl * 4
            else
                res.header["Cache-Control"] = "no-cache"
            end
        elseif res.status >= 300 and res.status ~= 304 then
            -- Never cache redirects
            res.header["Cache-Control"] = "no-cache"
        elseif cfg.cache_ttl ~= "origin" then
            local ttl = cfg.cache_ttl
            res.header["Cache-Control"] = "max-age=" .. ttl ..
                ", s-maxage=" .. ttl ..
                ", stale-while-revalidate=" .. ttl * 2 ..
                ", stale-if-error=" .. ttl * 4
        end
        if not (original_method == "HEAD") and (res.length == 0 or not res.has_body) then
            res.header["Cache-Control"] = "no-cache"
        end
        if res:is_cacheable() then
            res.header["Set-Cookie"] = ""
        end
    end)

    handler:bind("before_serve", function(res)
        res.header["cache-control"] = res.header["cache-control-backup"]
        res.header["cache-control-backup"] = ""

        if original_method == "HEAD" then
            ngx.header.content_length = nil
        end

        for _, h in ipairs({ "Via", "X-Cache" }) do
            local v = res.header[h]
            if v then
                if type(v) == "table" then v = table.concat(v, ", ") end
                res.header[h] = (v:gsub(":%d+", ""))
            end
        end
    end)

    -- Forces revalidation requests to ask for and store gzipped bodies
    handler:bind("before_save_revalidation_data", function(_, reval_headers)
        reval_headers["Accept-Encoding"] = "gzip"
    end)

    local ok, handler_err = handler:run()
    if not ok then
        ngx_log(ngx_ERR, "ledge error, falling back to origin: ", handler_err)
        return ngx.exec("@php_nocache")
    end
end


return _M
