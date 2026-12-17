-- Reports each worker's LuaJIT heap size, for perf/tools/monitor.py.
-- Process RSS is read from /proc by the monitor itself.
local _M = {}

local INTERVAL = 1


local function report(premature)
    if premature then return end
    local dict = ngx.shared.perf
    dict:set("lua_kb:" .. ngx.worker.pid(), collectgarbage("count"), 10)
end


function _M.start()
    report()
    local ok, err = ngx.timer.every(INTERVAL, report)
    if not ok then
        ngx.log(ngx.ERR, "perf_metrics: could not start timer: ", err)
    end
end


function _M.serve()
    local dict = ngx.shared.perf
    local workers = {}
    for _, key in ipairs(dict:get_keys(0)) do
        local pid = key:match("^lua_kb:(%d+)$")
        if pid then
            workers[#workers + 1] = '"' .. pid .. '":' .. string.format("%.1f", dict:get(key) or 0)
        end
    end
    ngx.header["Content-Type"] = "application/json"
    ngx.say('{"lua_kb":{', table.concat(workers, ","), '}}')
end


return _M
