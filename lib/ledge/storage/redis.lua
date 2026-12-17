local redis_connector = require "resty.redis.connector"

local tostring, pairs, ipairs, next, unpack, setmetatable, type =
      tostring, pairs, ipairs, next, unpack, setmetatable, type

local ngx_null = ngx.null
local ngx_log = ngx.log
local ngx_ERR = ngx.ERR
local ngx_WARN = ngx.WARN

local tbl_insert = table.insert
local tbl_concat = table.concat
local math_ceil = math.ceil
local tbl_copy_merge_defaults = require("ledge.util").table.copy_merge_defaults
local fixed_field_metatable = require("ledge.util").mt.fixed_field_metatable
local get_fixed_field_metatable_proxy =
    require("ledge.util").mt.get_fixed_field_metatable_proxy


local _M = {
    _VERSION = "2.7.0",
}


-- Default parameters
local defaults = setmetatable({
    redis_connector_params = {},

    max_size = 1024 * 1024,  -- Max storable size, in bytes

    -- Optional atomicity
    -- e.g. for use with a Redis proxy which doesn't support transactions
    supports_transactions = true,
}, fixed_field_metatable)


-- Redis key namespace
local KEY_PREFIX = "ledge:entity:"


-- Returns the Redis keys for entity_id.
--
-- The body is stored as a single Redis string, written with one SET once
-- the whole body has arrived (see get_writer) and read back with GETRANGE,
-- rather than as a list - so the whole entity is one plain string value,
-- eligible for tiering to disk under backends (e.g. DragonflyDB) which only
-- support this for strings, not lists/hashes/etc.
--
-- has_esi records whether *any* chunk contained ESI markup when the body
-- was originally scanned, for the entity as a whole rather than per
-- chunk. Pages that don't use ESI (most) are unaffected; pages that do
-- simply run the whole body through the ESI filter on serve, rather than
-- skipping the parts of it already known to be ESI-free.
local function entity_keys(entity_id)
    if entity_id then
        return {
            body        = KEY_PREFIX .. "{" .. entity_id .. "}" .. ":body",
            body_esi    = KEY_PREFIX .. "{" .. entity_id .. "}" .. ":body_esi",
        }
    end
end


-- Creates a new (disconnected) storage instance
--
-- @return  table   The module instance
function _M.new()
    return setmetatable({
        redis = {},
        params = {},

        _reader_cursor = 0,
    }, get_fixed_field_metatable_proxy(_M))
end


-- Connects to the Redis storage backend
--
-- @param   table   Module instance (self)
-- @param   table   Storage params
function _M.connect(self, user_params)
    -- take user_params by value and merge with defaults
    user_params = tbl_copy_merge_defaults(user_params, defaults)
    self.params = user_params

    local rc, err = redis_connector.new(
        user_params.redis_connector_params
    )
    if not rc then
        return nil, err
    end

    local redis, err = rc:connect()
    if not redis then
        return nil, err
    else
        self.redis = redis
        return self, nil
    end
end


-- Closes the Redis connection (placing back on the keepalive pool)
--
-- @param   table   Module instance (self)
function _M.close(self)
    self._reader_cursor = 0

    local redis = self.redis
    if redis then
        local rc, err = redis_connector.new(
            self.params.redis_connector_params
        )
        if not rc then
            return nil, err
        end
        return rc:set_keepalive(redis)
    end
end


-- Returns the maximum size this connection is prepared to store.
--
-- @param   table   Module instance (self)
-- @return  number  Size (bytes)
function _M.get_max_size(self)
    return self.params.max_size
end


-- Returns a boolean indicating if the entity exists.
--
-- @param   table   Module instance (self)
-- @param   string  The entity ID
-- @return  boolean (exists)
-- @return  string  err (or nil)
function _M.exists(self, entity_id)
    local keys = entity_keys(entity_id)
    if not keys then
        return nil, "no entity id"
    else
        local redis = self.redis

        redis:init_pipeline(2)
        redis:exists(keys.body)
        redis:exists(keys.body_esi)
        local res, err = redis:commit_pipeline()

        if not res and err then
            return nil, err
        elseif res == ngx_null or #res < 2 then
            return nil, "expected 2 pipelined command results"
        else
            return res[1] == 1 and res[2] == 1
        end
    end
end


-- Deletes an entity
--
-- @param   table   Module instance (self)
-- @param   string  The entity ID
-- @return  boolean success
-- @return  string  err (or nil)
function _M.delete(self, entity_id)
    local key_chain = entity_keys(entity_id)
    if key_chain then
        local keys = {}
        for _, v in pairs(key_chain) do
            tbl_insert(keys, v)
        end
        local res, err = self.redis:del(unpack(keys))
        if res == 0 and not err then
            return false, nil
        else
            return res, err
        end
    end
end


-- Sets the time-to-live for an entity
--
-- @param   table   Module instance (self)
-- @param   string  The entity ID
-- @param   number  TTL (seconds)
-- @return  boolean success
-- @return  string  err (or nil)
function _M.set_ttl(self, entity_id, ttl)
    local key_chain = entity_keys(entity_id)
    if key_chain then
        local res, err
        for _,key in pairs(key_chain) do
            res, err = self.redis:expire(key, ttl)
        end
        if not res then
            return res, err
        elseif res == 0 then
            return false, "entity does not exist"
        else
            return true, nil
        end
    end
end


-- Gets the time-to-live for an entity
--
-- @param   table   Module instance (self)
-- @param   string  The entity ID
-- @return  number  ttl
-- @return  string  err (or nil)
function _M.get_ttl(self, entity_id)
    local key_chain = entity_keys(entity_id)
    if next(key_chain) then
        local res, err = self.redis:ttl(key_chain.body)
        if not res then
            return res, err
        elseif res == -2 then
            return false, "entity does not exist"
        elseif res == -1 then
            return false, "entity does not have a ttl"
        else
            return res, nil
        end
    end
end


-- Returns an iterator for reading the body in buffer_size windows, via
-- GETRANGE over the single body string.
--
-- The caller is expected to have already confirmed the entity exists (e.g.
-- via exists()), but that check and this call are two separate round trips
-- to Redis - under eviction pressure the entity can still vanish in
-- between. So we re-check here too: if there's nothing to read despite the
-- caller believing there should be, we return nil, err rather than an
-- iterator which would silently yield zero chunks (i.e. an empty body).
--
-- Because the body is one key, loss is all-or-nothing (unlike a per-chunk
-- key scheme, where one chunk out of many could be evicted independently)
-- - STRLEN alone is enough to catch a vanished entity upfront, before any
-- of it is read.
--
-- @param   table       Module instance (self)
-- @param   table       Response object
-- @return  function    Iterator, returning chunk, err, has_esi for each call
-- @return  string      err (only set if a reader could not be returned)
function _M.get_reader(self, res)
    local redis = self.redis
    local entity_id = res.entity_id
    local entity_keys = entity_keys(entity_id)

    local body_len, err = redis:strlen(entity_keys.body)
    if not body_len or body_len == ngx_null then
        return nil, err
    elseif body_len == 0 then
        return nil, "entity has no body in storage"
    end

    local has_esi, err = redis:get(entity_keys.body_esi)
    if not has_esi or has_esi == ngx_null then
        return nil, err or "entity has no body_esi flag in storage"
    end
    has_esi = has_esi == "true"

    return function(buffer_size)
        local cursor = self._reader_cursor
        if cursor >= body_len then return nil end

        -- No buffer_size means "give me everything remaining" in one go
        -- (e.g. a caller not doing incremental/range-based streaming),
        -- rather than requiring every caller to know/care about chunking.
        --
        -- Likewise, if the entity has ESI markup anywhere, don't chunk on
        -- read at all: a tag could otherwise be split across an
        -- arbitrary buffer_size-sized boundary that has nothing to do
        -- with where the tag actually is in the body (unlike the
        -- original per-network-chunk scan, which buffers and reassembles
        -- tags split across upstream reads). The ESI process filter
        -- expects to find a complete tag within a single chunk it's
        -- handed; splitting one across two GETRANGE windows means
        -- neither half matches, and it's served unprocessed. Bodies are
        -- bounded by max_size regardless, and ESI-using pages are a
        -- minority, so reading the whole thing in one go here is an
        -- acceptable one-off memory cost for those pages specifically.
        local last
        if not buffer_size or has_esi then
            last = body_len - 1
        else
            last = cursor + buffer_size - 1
            if last > body_len - 1 then last = body_len - 1 end
        end

        local chunk, err = redis:getrange(entity_keys.body, cursor, last)
        if not chunk then return nil, err, nil end

        -- GETRANGE on a missing key returns an empty string (not ngx.null
        -- like GET), so that's our signal the entity vanished mid-read.
        -- Distinct from a clean EOF (nil, nil, nil) - the caller must not
        -- treat this as the body having ended successfully.
        if chunk == ngx_null or chunk == "" then
            ngx_log(ngx_WARN,
                "entity removed during read, ",
                entity_keys.body
            )
            return nil, "entity removed during read", nil
        end

        self._reader_cursor = cursor + #chunk

        return chunk, nil, has_esi
    end
end


-- Returns the error from a reply, or nil if the reply is not an error.
-- lua-resty-redis returns error replies inside a pipeline or an EXEC result
-- as { false, err }.
local function reply_error(reply)
    if reply == nil then
        return "no reply"
    elseif type(reply) == "table" and reply[1] == false then
        return reply[2] or "error reply"
    end
end


-- Sends a complete body and its has_esi flag, each with one SET, in a
-- single round trip. Returns true, or nil and an error if any part failed.
--
-- Every reply is checked, not just EXEC's: DragonflyDB checks memory limits
-- when a queued command runs, not when it is queued, so under memory
-- pressure EXEC succeeds while a SET inside it was refused with "Out of
-- memory". (Redis refuses at queue time, and EXEC then fails with
-- EXECABORT.)
local function send_body(self, entity_keys, body, esi, ttl)
    local redis = self.redis
    local transaction = self.params.supports_transactions

    redis:init_pipeline(transaction and 4 or 2)
    if transaction then redis:multi() end
    redis:set(entity_keys.body, body, "EX", ttl)
    redis:set(entity_keys.body_esi, esi, "EX", ttl)
    if transaction then redis:exec() end

    local res, err = redis:commit_pipeline()
    if not res then return nil, err end

    for _, reply in ipairs(res) do
        local e = reply_error(reply)
        if e then return nil, e end
    end

    if transaction then
        local exec = res[4]
        if exec == ngx_null then
            return nil, "transaction aborted"
        end
        for _, reply in ipairs(exec) do
            local e = reply_error(reply)
            if e then return nil, e end
        end
    end

    return true
end


-- Writes a complete body to storage. On failure, tries to delete whatever
-- part of it was written, so an entity is either whole or absent.
local function write_body(self, entity_keys, body, has_esi, ttl)
    if ttl < 1 then ttl = 1 end
    ttl = math_ceil(ttl)

    local ok, err = send_body(self, entity_keys, body, tostring(has_esi), ttl)
    if not ok then
        local deleted, del_err =
            self.redis:del(entity_keys.body, entity_keys.body_esi)
        if not deleted or deleted == ngx_null then
            ngx_log(ngx_ERR, "failed to clean up entity: ", del_err)
        end
        return nil, err
    end

    return true
end


-- Returns an iterator which passes chunks through from the response's body
-- reader, collecting them as they go, and writes the body to storage once it
-- is complete.
--
-- The body is held in the nginx worker until then (up to max_size), and
-- written with a single SET, rather than APPENDed to storage chunk by chunk
-- inside a MULTI held open for the whole download. That means:
--
-- * Nothing is held in the store while the body streams. Before, every
--   chunk sat in the connection's MULTI queue in Redis/DragonflyDB until
--   EXEC, for as long as the upstream took to send it.
-- * The store makes one allocation of the final size, instead of
--   reallocating the string as each APPEND grows it. Under constant churn
--   those reallocations fragment the allocator, so RSS drifts above
--   used_memory; DragonflyDB refuses every write once RSS passes
--   maxmemory * rss_oom_deny_ratio.
-- * One round trip per body, instead of one per chunk.
--
-- If we cross the max_size boundary, or error for any reason, we drop what
-- we've collected and keep yielding chunks to be served, writing nothing.
--
-- @param   table       Module instance (self)
-- @param   table       Response object
-- @param   number      time-to-live
-- @param   function    onsuccess callback
-- @param   function    onfailure callback
-- @return  function    Iterator, returning chunk, err, has_esi for each call
function _M.get_writer(self, res, ttl, onsuccess, onfailure)
    local max_size = self.params.max_size
    local entity_keys = entity_keys(res.entity_id)

    local failed = false
    local failed_reason = ""
    local finished = false

    local buffer = {}
    local nchunks = 0
    local size = 0
    -- Whether any chunk was found (at fetch time) to contain ESI markup,
    -- for the entity as a whole - see entity_keys() above.
    local entity_has_esi = false
    local reader = res.body_reader

    local function fail(reason)
        failed = true
        failed_reason = reason
        buffer = nil  -- free it now; we keep serving regardless
    end

    return function(buffer_size)
        local chunk, err, has_esi = reader(buffer_size)

        if finished then
            return chunk, err, has_esi
        end

        if not chunk and err then
            fail("upstream error: " .. err)
        end

        if chunk and not failed then  -- Collect it
            size = size + #chunk
            if has_esi then entity_has_esi = true end

            if max_size and size > max_size then
                fail("body is larger than " .. max_size .. " bytes")
            else
                nchunks = nchunks + 1
                buffer[nchunks] = chunk
            end

        elseif not chunk then  -- We're finished
            finished = true

            if not failed and size > 0 then
                -- A zero-length body has no entity at all, matching the
                -- pre-write state.
                local body = tbl_concat(buffer, "", 1, nchunks)
                buffer = nil
                local ok, e = write_body(self, entity_keys, body, entity_has_esi, ttl)
                if not ok then
                    fail("error writing: " .. tostring(e))
                end
            end

            if failed then
                local ok, e = pcall(onfailure, failed_reason)
                if not ok then ngx_log(ngx_ERR, e) end
            else
                local ok, e = pcall(onsuccess, size)
                if not ok then ngx_log(ngx_ERR, e) end
            end
        end

        -- Always bubble up
        return chunk, err, has_esi
    end
end


return _M
