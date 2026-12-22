-- car_time_guard.lua
-- Atomically advance per-signal values and timestamps in Redis only when the
-- new sample time is strictly newer than the stored one.
--
-- Note: KEYS[1] and KEYS[2] must hash to the same cluster slot. This deployment
-- runs Redis in standalone (cluster-mode disabled) so the cross-slot restriction
-- does not apply; the two keys share no hash tag by design.
--
-- KEYS[1] = vehicle:{id}:signals  hash field -> value
-- KEYS[2] = vehicle:{id}:timestamps  hash field -> epoch-ms string
-- ARGV[1] = iotTimestampMs  (IoT arrival epoch ms, string)
-- ARGV[2] = maxAgeSeconds   (live.max.age.seconds, string)
-- ARGV[3..] = triplets: signalId, signalValue, sampleTimeMs
--             (sampleTimeMs is epoch ms, string)
--
-- For each signal triplet:
--   1. Parse sampleTimeMs.
--   2. Clamp: if sampleTimeMs > iotTimestampMs + 300000 ms (5 min), use iotTimestampMs.
--      A car clock ahead of IoT arrival time would otherwise permanently lock the value.
--   3. Skip:  if sampleTimeMs < iotTimestampMs - (maxAgeSeconds * 1000), skip the
--      live write (the sample is outside the plausibility window).
--   4. Compare stored time (or 0 if absent); advance only when sampleTimeMs > storedMs.
--
-- Returns: array of signalIds whose value and timestamp advanced.
local sigKey    = KEYS[1]
local tsKey     = KEYS[2]
local iotTs     = tonumber(ARGV[1])
local maxAgeMs  = tonumber(ARGV[2]) * 1000
local clampCeil = iotTs + 300000
local ageFloor  = iotTs - maxAgeMs
local advanced  = {}
local i = 3
while i <= #ARGV do
    local sigId      = ARGV[i]
    local sigVal     = ARGV[i + 1]
    local sampleTime = tonumber(ARGV[i + 2])
    i = i + 3
    if sampleTime ~= nil then
        -- Clamp future times to arrival time (bad car clock guard)
        if sampleTime > clampCeil then
            sampleTime = iotTs
        end
        -- Skip samples outside the plausibility window
        if sampleTime >= ageFloor then
            local stored   = redis.call('HGET', tsKey, sigId)
            local storedMs = stored and tonumber(stored) or 0
            if sampleTime > storedMs then
                redis.call('HSET', sigKey, sigId, sigVal)
                redis.call('HSET', tsKey, sigId, tostring(sampleTime))
                advanced[#advanced + 1] = sigId
            end
        end
    end
end
return advanced
