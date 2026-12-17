-- Synthetic origin. Every URL gets a deterministic status, size and body, so a
-- revalidation or a repeat run gets the same response.
--
-- Sizes are *compressed* (gzip) sizes, because ledge mostly stores gzipped
-- bodies: clients and revalidations send Accept-Encoding: gzip, and the 8081
-- server compresses. The page is generated RAW_RATIO times bigger than the
-- target, with roughly the compressibility of real HTML, so that nginx's gzip
-- output lands near the target.
local ngx_crc32 = ngx.crc32_long
local str_sub = string.sub
local str_find = string.find
local str_rep = string.rep
local floor = math.floor
local tbl_concat = table.concat

local _M = {}

local DELAY_MS = tonumber(os.getenv("ORIGIN_DELAY_MS")) or 40
local JITTER_MS = tonumber(os.getenv("ORIGIN_JITTER_MS")) or 40
local RAW_RATIO = tonumber(os.getenv("ORIGIN_RAW_RATIO")) or 4.2
local LARGE_SHARE = tonumber(os.getenv("ORIGIN_LARGE_SHARE")) or 0
local LARGE_MAX = tonumber(os.getenv("ORIGIN_LARGE_MAX")) or 4000000

-- Compressed size of 200 responses served through ledge on dim-platform
-- (body_bytes_sent, 1,223 requests sampled from the live log, Dec 2026), as
-- {cumulative share, bytes}. Interpolated linearly between points.
local SIZE_CDF = {
    { 0.000, 2000 },
    { 0.008, 4096 },
    { 0.065, 16384 },
    { 0.100, 22000 },
    { 0.500, 26334 },
    { 0.750, 27252 },
    { 0.900, 29808 },
    { 0.912, 32768 },
    { 0.950, 46330 },
    { 0.962, 65536 },
    { 0.990, 79357 },
    { 1.000, 93000 },
}

-- Fixed sizes seen for specific pages.
local FIXED_SIZES = {
    ["/"] = 79357,
    ["/feed.rss"] = 60000,
    ["/rss/news.rss"] = 60000,
}

local NOT_FOUND_SIZE = 14534

local corpus      -- pseudo-HTML, generated once per worker
local corpus_len


-- Park-Miller generator, so the corpus is identical in every worker and every
-- run. Products stay below 2^53, so it is exact in LuaJIT's doubles.
local function lcg(seed)
    local state = seed
    return function(n)
        state = (state * 16807) % 2147483647
        return state % n
    end
end


local function build_corpus(bytes)
    local rand = lcg(42)
    local letters = "abcdefghijklmnopqrstuvwxyzeeaaiioouu"
    local words = {}
    for i = 1, 400 do
        local len = 3 + rand(8)
        local w = {}
        for j = 1, len do
            local k = rand(#letters) + 1
            w[j] = str_sub(letters, k, k)
        end
        words[i] = tbl_concat(w)
    end

    local function sentence(n)
        local s = {}
        for i = 1, n do s[i] = words[rand(#words) + 1] end
        return tbl_concat(s, " ")
    end

    local parts, size = {}, 0
    while size < bytes do
        local part
        if rand(10) < 5 then
            local id = 700000 + rand(70000)
            local slug = words[rand(#words) + 1] .. "-" .. words[rand(#words) + 1]
            part = '<li class="c-teaser c-teaser--small"><a class="c-teaser__link" href="/news/'
                .. id .. "/" .. slug .. '"><img class="c-teaser__image" src="/assets/uploads/'
                .. id .. "/" .. slug .. '.jpg" alt="' .. sentence(4)
                .. '" loading="lazy" width="320" height="180"><span class="c-teaser__title">'
                .. sentence(6) .. "</span></a></li>\n"
        else
            part = '<p class="c-article__paragraph">' .. sentence(30 + rand(30)) .. "</p>\n"
        end
        parts[#parts + 1] = part
        size = size + #part
    end
    return tbl_concat(parts)
end


function _M.init()
    corpus = build_corpus(4 * 1024 * 1024)
    corpus_len = #corpus
end


-- Uniform [0, 1) from a string, independent per salt.
local function unit(key, salt)
    return ngx_crc32(salt .. key) / 4294967296
end


local function size_for(u)
    for i = 2, #SIZE_CDF do
        local p1, s1 = SIZE_CDF[i][1], SIZE_CDF[i][2]
        if u <= p1 then
            local p0, s0 = SIZE_CDF[i - 1][1], SIZE_CDF[i - 1][2]
            return floor(s0 + (s1 - s0) * (u - p0) / (p1 - p0))
        end
    end
    return SIZE_CDF[#SIZE_CDF][2]
end


local HEAD = '<!DOCTYPE html>\n<html lang="nl"><head><meta charset="utf-8">'
    .. '<title>Synthetic page</title></head><body>\n<main class="c-page">\n'
local FOOT = "</main>\n</body></html>\n"


local function body_of(key, raw_size)
    local inner = raw_size - #HEAD - #FOOT
    if inner < 0 then inner = 0 end
    local parts = { HEAD }
    local offset = floor(unit(key, "offset") * corpus_len)
    while inner > 0 do
        local take = corpus_len - offset
        if take > inner then take = inner end
        parts[#parts + 1] = str_sub(corpus, offset + 1, offset + take)
        inner = inner - take
        offset = 0
    end
    parts[#parts + 1] = FOOT
    return tbl_concat(parts)
end


function _M.handle()
    local uri = ngx.var.uri
    local key = (ngx.var.host or "") .. (ngx.var.request_uri or uri)

    if DELAY_MS > 0 or JITTER_MS > 0 then
        ngx.sleep((DELAY_MS + unit(key .. ngx.now(), "jitter") * JITTER_MS) / 1000)
    end

    -- Trailing slashes redirect, as Craft does.
    if #uri > 1 and str_sub(uri, -1) == "/" then
        return ngx.redirect(str_sub(uri, 1, -2), 301)
    end

    local status = 200
    local target
    if uri ~= "/" and unit(key, "status") < 0.03 then
        status = 404
        target = NOT_FOUND_SIZE
    elseif unit(key, "large") < LARGE_SHARE then
        target = 262144 + floor(unit(key, "large-size") * (LARGE_MAX - 262144))
    else
        target = FIXED_SIZES[uri] or size_for(unit(key, "size"))
    end

    local body = body_of(key, floor(target * RAW_RATIO))

    ngx.status = status
    ngx.header["Content-Type"] = "text/html; charset=UTF-8"
    ngx.header["Content-Length"] = #body
    ngx.header["X-Powered-By"] = "Craft CMS"
    ngx.header["X-Origin-Target-Bytes"] = target
    ngx.header["Set-Cookie"] = "CRAFT_CSRF_TOKEN=" .. ngx_crc32(key) .. "; path=/; HttpOnly"
    -- As dim-platform's Craft sends: listing pages (the home page and
    -- section indexes) for 5 minutes, everything else for a day, both
    -- stale-while-revalidate for a day. Ledge uses these when
    -- CACHE_TTL=origin, as dim-platform does.
    local listing = uri == "/" or not str_find(uri, "/", 2, true)
    ngx.header["Cache-Control"] = "public, max-age=0, s-maxage=" ..
        (listing and 300 or 86400) .. ", stale-while-revalidate=86400"
    if ngx.req.get_method() ~= "HEAD" then
        ngx.print(body)
    end
end


return _M
