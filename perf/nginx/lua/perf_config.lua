-- Settings for the lab's nginx, from environment variables (see
-- perf/docker-compose.yml). Defaults match dim-platform production.
local function num(name, default)
    return tonumber(os.getenv(name)) or default
end

local function flag(name, default)
    local v = os.getenv(name)
    if v == nil or v == "" then return default end
    return v == "1" or v == "true"
end

local redis_url = os.getenv("REDIS_URL") or "redis://dragonfly:6379/10"

-- staticCache.ttl: "origin" (use the origin's Cache-Control and Vary), or a
-- number of seconds (minutes in the chart) to override them with.
local cache_ttl = os.getenv("CACHE_TTL") or "origin"
if cache_ttl ~= "origin" then
    cache_ttl = tonumber(cache_ttl) or 36000
end

return {
    redis_url = redis_url,
    redis_host = redis_url:match("^redis://([^:/]+)") or "dragonfly",
    redis_port = tonumber(redis_url:match("^redis://[^:/]+:(%d+)")) or 6379,
    redis_db = tonumber(redis_url:match("/(%d+)$")) or 0,
    jobs_db = num("JOBS_DB", 10),

    cache_ttl = cache_ttl,
    cache_errors_ttl = num("CACHE_ERRORS_TTL", 120),
    include_get = flag("INCLUDE_GET", false),
    keep_cache_for = num("KEEP_CACHE_FOR", 2419200),
    max_size = num("MAX_SIZE", 1024 * 1024 * 5),
    buffer_size = num("BUFFER_SIZE", 2^16),

    esi_enabled = flag("ESI_ENABLED", false),
    static_backup = flag("STATIC_BACKUP", false),

}
