-- asm.lua -- the atomic arbiter for the 33GOD Agent State Machine.
--
-- The hook process is only a PROPOSER: it sends one commutative signal and
-- forgets it. THIS is the serialization point. Redis is single-threaded and
-- EVAL is atomic, so N racing hooks from N panes need no owning process, no
-- CAS retry, no WATCH/MULTI, and cannot lose an update. The `from` in every
-- transition is provably the value that was replaced, because the compare and
-- the write are one indivisible operation.
--
-- Counter deltas are commutative and floored, so signal ARRIVAL ORDER does not
-- matter -- which is the property that lets three parallel Bash calls produce
-- exactly ONE working->tool_running edge instead of three.
--
-- Returns the transition JSON when the derived level CHANGED, else nil. A
-- no-op edge never escapes, so a side-effect handler cannot fire on a
-- self-transition.
--
-- Loaded by statekit.Script WITH core/statekit_prelude.lua prepended, so the
-- `sk` table (server clock, HGETALL, stream+publish) is in scope. ASM is
-- consumer 1 of that kit; see the README's statekit section.

local hkey  = KEYS[1]   -- asm:a:{scope}        HASH   current state
local tkey  = KEYS[2]   -- asm:t:{scope}        STREAM transition log
local lkey  = KEYS[3]   -- asm:lane:{scope}     ZSET   lane_id -> last_ms
local live  = KEYS[4]   -- asm:live             ZSET   scope -> last_ms
local pidx  = KEYS[5]   -- asm:idx:pane:{zs}:{p} STRING scope pointer
local seen_key = KEYS[6]   -- asm:seen             HASH   (cli|type) -> last fired
local sig        = ARGV[1]
local ttl        = tonumber(ARGV[2])
local lane       = ARGV[3]
local meta       = cjson.decode(ARGV[4])
local lane_grace = tonumber(ARGV[5])
local err_grace  = tonumber(ARGV[6])
local att_ms     = tonumber(ARGV[7])
local maxlen     = tonumber(ARGV[8])
local scope      = ARGV[9]

-- Older callers pass only five/six keys. Strip the known "asm:a:" + scope
-- suffix, not a pattern that could mistake part of the scope for the prefix.
local channel = KEYS[7] or
  (string.sub(hkey, 1, #hkey - #'asm:a:' - #scope) .. 'asm:transitions')

-- Signals a SURFACE may send. A surface observes a human; it does not run the
-- agent, so it may only ever RELAX state. Enforced structurally below rather
-- than trusted per-branch, so the next surface (deckard, the LED wall, Holocene)
-- inherits the constraint instead of rediscovering it.
local SURFACE = { ack = true }

-- A gate is not a bell, so it does not get the bell's 30-minute cap: an agent
-- can sit on a permission prompt for hours, and expiring it would report
-- `working` for an agent that is still blocked -- the exact false negative this
-- split exists to remove. Read from meta (never a new ARGV: a caller holding an
-- older signature is how the telemetry write once half-applied this script).
-- The real bound on a gate is /proc liveness, which the sweeper owns.
local nothing
-- Server clock, so racing hooks from different processes share one timebase.
local now = sk.now_ms()

local prefix = string.sub(hkey, 1, #hkey - #'asm:a:' - #scope)
local configkey = prefix .. 'asm:config:' .. scope
local cur = sk.hgetall(hkey)
if type(meta.snapshot) == 'table' then
  for key, value in pairs(meta.snapshot) do
    if (cur[key] or '') ~= value then return nil end
  end
end
if not cur['projection_config'] then cur['projection_config'] = redis.call('GET', configkey) end
if sig == 'observe_alive' then
  if redis.call('EXISTS', hkey) == 1 then
    return cjson.encode({observed_alive = redis.call('HINCRBY', hkey, 'liveness_seq', 1)})
  end
  return nil
end
if sig == 'expire' then
  local activity = tonumber(cur['activity_ms']) or 0
  if activity > 0 and activity == tonumber(meta.expected_activity) and activity <= tonumber(meta.expire_before)
     and (cur['activity_seq'] or '0') == tostring(meta.expected_revision or '0')
     and (cur['liveness_seq'] or '0') == tostring(meta.expected_liveness or '0') then
    redis.call('DEL', hkey, lkey)
    redis.call('ZREM', live, scope)
    if pidx ~= '' and redis.call('GET', pidx) == scope then redis.call('DEL', pidx) end
    local marker = string.sub(hkey, 1, #hkey - #'asm:a:' - #scope) .. 'asm:expired:' .. scope
    redis.call('SET', marker, 'expired', 'EX', ttl)
    return 'expired'
  end
  return nil
end
local function num(k) return tonumber(cur[k]) or 0 end

-- Coerce anything into a value redis.call will accept.
--
-- NOT paranoia: cjson decodes JSON `null` to `cjson.null`, a LIGHTUSERDATA,
-- which is TRUTHY in Lua. So the obvious `meta.foo or ''` does NOT catch a
-- null -- it passes the userdata straight through and Redis aborts the whole
-- script with "arguments must be strings or integers", killing the state
-- write silently and fail-open. One null anywhere in meta would have taken
-- the entire machine down with no error anyone would ever see.
--
-- sk.str (the kit's coercion) is the same idea but NOT the same bytes: it keeps
-- a float's fraction and maps booleans to '1'/'0', where this floors with %d
-- and maps booleans to ''. The state hash and the transition payload have
-- always carried this form, so asm keeps its own copy.
local function s(v)
  local t = type(v)
  if t == 'string' then return v end
  if t == 'number' then return string.format('%d', math.floor(v)) end
  return ''
end

local prev          = cur['state']
-- Refuse an unmatched or identity-less end before any writes, including the
-- main-lane initialization below.
if sig == 'session_end' and
   (s(meta.session_id) == '' or s(meta.session_id) ~= (cur['session_id'] or '')) then return nil end
local turn          = num('turn')
local tools         = num('tools')
local blocked_until = num('blocked_until')   -- a BELL: answered by being seen
local gated_until   = num('gated_until')     -- a GATE: answered only by a keypress
local err_ms        = num('err_ms')
local seq           = num('seq')

-- An `ack` is a statement ABOUT an existing agent, never a claim that one
-- exists. Nothing else in this script can be called for a scope that has no
-- row, because every other signal originates from that agent's own process;
-- `ack` originates from a SURFACE, which can be looking at a pane whose row
-- already expired. Minting a row here would resurrect a dead agent as `idle`
-- every time the human walked past its tab.
if SURFACE[sig] and (prev == nil or prev == '') then return nil end

-- The richer projection is part of this same atomic arbitration, not a second
-- consumer fold. Legacy callers that omit the projection marker are unchanged.
if meta.projection_v1 == true then
  local sid = s(meta.session_id)
  local fence = prefix .. 'asm:session:' .. redis.sha1hex(scope .. '\0' .. sid)
  local eventkey = fence .. ':events'
  local eid = s(meta.event_id)
  if meta.hook_activity == true and sid ~= '' and (redis.call('HGET', fence, 'terminal') == '1' or redis.call('HGET', fence, 'superseded') == '1') then return nil end
  if meta.hook_activity == true and sid ~= '' and eid ~= '' and redis.call('SISMEMBER', eventkey, eid) == 1 then return nil end
  if meta.hook_activity == true and sid ~= '' and eid ~= '' and redis.call('SCARD', eventkey) >= 100000 then
    redis.call('HSET', fence, 'accounting', 'refused_identity_limit')
    return cjson.encode({asm_refused = 'identity_limit', scope = scope})
  end
  if meta.hook_activity == true and sid ~= '' then
    local ownerkey = prefix .. 'asm:owner:' .. scope
    local owner = redis.call('GET', ownerkey) or cur['session_id'] or ''
    if redis.call('HGET', fence, 'superseded') == '1' then return nil end
    if owner ~= '' and owner ~= sid then
      if sig ~= 'start' and sig ~= 'prompt' then return nil end
      local oldfence = prefix .. 'asm:session:' .. redis.sha1hex(scope .. '\0' .. owner)
      redis.call('HSET', oldfence, 'superseded', '1')
    end
    redis.call('SET', ownerkey, sid)
  end
  if meta.hook_activity == true and sid ~= '' and eid ~= '' then
    if redis.call('SISMEMBER', eventkey, eid) == 1 or redis.call('HGET', fence, 'terminal') == '1' then return nil end
    if redis.call('SCARD', eventkey) >= 100000 then
      redis.call('HSET', fence, 'accounting', 'refused_identity_limit')
      return cjson.encode({asm_refused = 'identity_limit', scope = scope})
    end
    redis.call('SADD', eventkey, eid)
  elseif meta.hook_activity == true and sid ~= '' and redis.call('HGET', fence, 'terminal') == '1' then
    return nil
  end
  local configured_ttl = ttl
  if cur['projection_config'] then
    local valid, cfg = pcall(cjson.decode, cur['projection_config'])
    if valid and type(cfg) == 'table' then configured_ttl = math.max(ttl, math.ceil((tonumber(cfg.inactivity_ms) or 86400000) / 1000) * 2) end
  end
  ttl = configured_ttl
  local p = { lanes = {}, projects = {}, events = {}, work_ms = 0, work_since = 0 }
  if cur['projection_v1'] then
    local ok, decoded = pcall(cjson.decode, cur['projection_v1'])
    if ok and type(decoded) == 'table' then p = decoded end
  end
  p.lanes = p.lanes or {}; p.projects = p.projects or {}; p.events = p.events or {}
  p.work_ms = tonumber(p.work_ms) or 0; p.work_since = tonumber(p.work_since) or 0
  local incoming_sid = s(meta.session_id)
  local changed_session = incoming_sid ~= '' and cur['session_id'] and cur['session_id'] ~= '' and incoming_sid ~= cur['session_id'] and sig ~= 'session_end' and sig ~= 'gone'
  if changed_session then
    p = { lanes = {}, projects = {}, events = {}, work_ms = 0, work_since = 0 }
    redis.call('HDEL', hkey, 'subscription_v1')
  end
  local generation = redis.call('GET', configkey .. ':generation') or '0'
  local persisted_subs = sid ~= '' and redis.call('HGET', fence, 'subscription_generation') == generation and redis.call('HGET', fence, 'subscription_v1') or nil
  if persisted_subs then cur['subscription_v1'] = persisted_subs
  elseif sid ~= '' and redis.call('HGET', fence, 'subscription_generation') ~= generation then cur['subscription_v1'] = nil end
  local matched_completion = false
  if sid == '' and eid ~= '' and p.events[eid] then return nil end
  if sid == '' and eid ~= '' then p.events[eid] = true end
  if sid ~= '' and (sig == 'session_end' or sig == 'gone') and meta.hook_activity == true then
    redis.call('HSET', fence, 'terminal', '1')
  end
  if p.work_since > 0 then p.work_ms = p.work_ms + math.max(0, now - p.work_since); p.work_since = 0 end
  local main = cur['main_lane'] or lane
  if main == '' or sig == 'start' then main = lane end
  local target = lane
  if lane == 'main' then target = main end
  local id = s(meta.tool_id)
  if sig == 'start' then
    p.lanes = {}; p.lanes[main] = { frames = {} }
  elseif sig == 'session_end' or sig == 'gone' then
    p.lanes = {}
  elseif sig == 'quiesce' then
    if p.lanes[main] then p.lanes[main].frames = {}; p.lanes[main].turn = false end
  elseif sig == 'sub_start' then
    if target ~= main then p.lanes[target] = p.lanes[target] or { frames = {} } end
  elseif sig == 'sub_done' then
    if target ~= main then p.lanes[target] = nil end
  elseif sig == 'prompt' or sig == 'tool_req' or sig == 'tool_done' or sig == 'fail' then
    p.lanes[target] = p.lanes[target] or { frames = {} }
    local frames = p.lanes[target].frames or {}
    p.lanes[target].frames = frames
    if sig == 'prompt' then
      p.lanes[target].frames = {}; p.lanes[target].turn = true
    elseif sig == 'tool_req' then
      local found = false
      if id ~= '' then for _, frame in ipairs(frames) do if frame == id then found = true end end end
      if not found and #frames < 64 then table.insert(frames, id) end
    elseif sig == 'tool_done' or (sig == 'fail' and id ~= '') then
      if id ~= '' then
        for i = #frames, 1, -1 do if frames[i] == id then table.remove(frames, i); matched_completion = true; break end end
      elseif #frames > 0 then table.remove(frames) end
    end
  end
  local working = false
  for _, item in pairs(p.lanes) do if item.turn == true or (item.frames and #item.frames > 0) then working = true end end
  local project = s(meta.project)
  if matched_completion and eid ~= '' and project ~= '' and cur['projection_config'] then
    local ok, cfg = pcall(cjson.decode, cur['projection_config'])
    if ok and type(cfg) == 'table' and type(cfg.subscriptions) == 'table' then
      local subs_state = {}
      if cur['subscription_v1'] then
        local valid, existing = pcall(cjson.decode, cur['subscription_v1'])
        if valid and type(existing) == 'table' then subs_state = existing end
      end
      for name, rule in pairs(cfg.subscriptions) do
        local allowed = false
        for _, candidate in ipairs(rule.projects) do if candidate == project then allowed = true end end
        if allowed then
          local state = subs_state[name] or { count = 0, fired = false, completed = {} }
          state.completed = state.completed or {}
          local identity = cjson.encode({target, id})
          if not state.fired and not state.completed[identity] then
            state.completed[identity] = true
            state.count = (tonumber(state.count) or 0) + 1
            if not state.fired and state.count >= rule.threshold then
              state.fired = true
              local subkey = string.sub(hkey, 1, #hkey - #'asm:a:' - #scope) .. 'asm:subscription:' .. scope
              redis.call('XADD', subkey, 'MAXLEN', '~', maxlen, '*', 'name', name, 'event_id', eid, 'session_id', incoming_sid, 'project', project)
              redis.call('PERSIST', subkey)
            end
            subs_state[name] = state
          end
        end
      end
      local encoded = cjson.encode(subs_state)
      redis.call('HSET', hkey, 'subscription_v1', encoded)
      if sid ~= '' then redis.call('HSET', fence, 'subscription_v1', encoded, 'subscription_generation', generation) end
    end
  end
  if project ~= '' and working then p.projects[project] = true end
  if working then p.work_since = now end
  local prior_employee = (not changed_session and cur['projection_employee']) or ''
  local prior_parent = (not changed_session and cur['projection_parent_scope']) or ''
  local stored_subs = sid ~= '' and redis.call('HGET', fence, 'subscription_generation') == generation and redis.call('HGET', fence, 'subscription_v1') or nil
  if sid ~= '' and not stored_subs then redis.call('HDEL', hkey, 'subscription_v1') end
  local stored_config = redis.call('GET', configkey)
  if stored_subs then redis.call('HSET', hkey, 'subscription_v1', stored_subs) end
  if stored_config then redis.call('HSET', hkey, 'projection_config', stored_config, 'projection_config_generation', generation) end
  redis.call('HSET', hkey, 'projection_v1', cjson.encode(p),
    'projection_main', main,
    'projection_employee', (s(meta.employee) ~= '' and s(meta.employee)) or prior_employee,
    'projection_parent_scope', (s(meta.parent_scope) ~= '' and s(meta.parent_scope)) or prior_parent)
end

-- ---- which lane is 'main'? ------------------------------------------------
--
-- SELF-CALIBRATING, and it has to be. CLAUDE_CODE_SESSION_ID is set in EVERY
-- child process Claude Code spawns -- hook runners included, not just Task
-- subagents -- so treating "that env var is set" as "this is a subagent"
-- would pin every claude agent at `delegating` forever. Observed directly
-- while building this.
--
-- Instead: the FIRST lane this scope ever reports IS main. Anything different
-- afterwards is a genuine second lane. No env var is trusted, it works
-- identically for all five CLIs, and a fresh `start` recalibrates it.
local main_lane = cur['main_lane']
if main_lane == nil or main_lane == '' or sig == 'start' then
  main_lane = lane
  redis.call('HSET', hkey, 'main_lane', s(lane))
end
local is_sub = (lane ~= '' and lane ~= 'main' and lane ~= main_lane)

-- ---- fold: commutative counter deltas ------------------------------------
--
-- `quiesce` and `prompt` zero the counters UNCONDITIONALLY. That is not
-- tidiness, it is the escape hatch for codex, whose PostToolUse fires on ~2%
-- of tool requests (17/734 measured over 6h). Pairing tool_req against
-- tool_done alone would wedge every codex agent in tool_running forever; the
-- next turn boundary always repairs it.

local gate_ms = tonumber(meta.gate_ms) or (12 * 3600 * 1000)

-- A late end for session A must not clear session B that already took over
-- the same live process/profile row. Session end is not process death.
if sig == 'session_end' then
  turn, tools, blocked_until, err_ms, gated_until = 0, 0, 0, 0, 0
  redis.call('DEL', lkey)
end

if sig == 'start' then
  turn, tools, blocked_until, err_ms, gated_until = 0, 0, 0, 0, 0
  redis.call('DEL', lkey)
elseif sig == 'prompt' then
  turn, tools, blocked_until, gated_until = 1, 0, 0, 0
elseif sig == 'tool_req' then
  turn  = 1
  tools = tools + 1
  -- Starting NEW work is unambiguous proof the human already unblocked us, so
  -- the attention window ends here. Without this, `awaiting_human` was sticky
  -- for the full 30 minutes: nothing but prompt/start/quiesce cleared it, so an
  -- agent that got a permission prompt, was approved, and carried on still read
  -- as blocked. Observed live at turn=1 tools=6.
  --
  -- Deliberately NOT cleared on tool_done: with parallel tools in flight, one
  -- COMPLETING says nothing about whether a permission prompt on another is
  -- still open. Completing old work is not evidence; starting new work is.
  blocked_until = 0
elseif sig == 'tool_done' then
  tools = tools - 1
  -- A claude permission gate is raised AFTER PreToolUse, so `tool_req` can never
  -- end it -- the gated tool is the one still waiting. The only proof an answer
  -- arrived is that the work DRAINED: a gated tool cannot complete unanswered.
  if tools <= 0 then gated_until = 0 end
elseif sig == 'sub_start' then
  turn = 1
  blocked_until, gated_until = 0, 0
  if is_sub then redis.call('ZADD', lkey, now, lane) end
elseif sig == 'sub_done' then
  -- claude has NO invocation_start binding (9 bindings, SubagentStop only), so
  -- its SubagentStop arrives orphaned. ZREM of an absent member is a no-op and
  -- ZCARD floors at 0, so the orphan cannot underflow into a negative count.
  if is_sub then redis.call('ZREM', lkey, lane) end
elseif sig == 'quiesce' then
  turn, tools, blocked_until, err_ms, gated_until = 0, 0, 0, 0, 0
  redis.call('DEL', lkey)
elseif sig == 'attention' then
  -- BELL vs GATE, from the SSOT (hooks.master.json attention_kind), never from
  -- a hardcoded native name -- guessing that is exactly how the old health check
  -- rotted. Two scalars, not one plus a kind: a bell arriving after a gate would
  -- overwrite a single field and let a glance clear a live block.
  if meta.attention_kind == 'gate' then
    gated_until = now + gate_ms
  else
    blocked_until = now + att_ms
  end
elseif sig == 'ack' then
  -- A HUMAN IS LOOKING AT IT. Arriving at the pane IS the answer to whatever
  -- raised `awaiting_human`, so the window closes on sight rather than on the
  -- 30-minute cap -- otherwise a bell you have already dealt with keeps
  -- ringing, which is exactly how a person learns to ignore the bell.
  --
  -- It clears ONLY the attention window. `err_ms` deliberately survives a
  -- glance: a failed turn is not resolved by being seen, and a red that
  -- vanishes when you look at it is a red you can never read. Counters are
  -- untouched for the same reason -- a tool still running is still running.
  blocked_until = 0
elseif sig == 'fail' then
  err_ms = now
elseif sig == 'discover' then
  -- The sweeper found a live agent process. Carries NO counter delta and never
  -- overwrites an observed state: it exists so a quiet agent stays in the table
  -- instead of ageing out of it. See the derive ladder below.
  nothing = true
elseif sig == 'stale' or sig == 'gone' then
  -- Sweeper verdicts. They carry no counter delta: the sweeper observed
  -- something the event stream cannot express (silence, or /proc vanishing),
  -- and the counters stay exactly as they were so a late signal self-heals
  -- back to the right level instead of resuming from a fiction.
  nothing = true
end

-- THE SURFACE CONSTRAINT, enforced structurally.
--
-- Whatever the branch above did, put back every field a surface is not
-- permitted to move. This runs AFTER the fold on purpose: it does not matter
-- what a future surface signal's branch touches, because the restore is
-- positional, not a reminder someone has to remember to honour. The only thing
-- a surface may do is LOWER the bell -- never raise it, never touch the gate,
-- never assert activity, never resolve a failure.
if SURFACE[sig] then
  turn        = num('turn')
  tools       = num('tools')
  err_ms      = num('err_ms')       -- a red is not resolved by being looked at
  gated_until = num('gated_until')  -- a keypress answers a gate; a glance does not
  if blocked_until > num('blocked_until') then
    blocked_until = num('blocked_until')
  end
end

if tools < 0  then tools = 0  end
if tools > 64 then tools = 64 end
if turn  < 0  then turn  = 0  end

-- A non-main lane seen recently means a subagent is live. Refresh on any
-- in-turn signal so a long-running subagent does not decay mid-flight.
if is_sub and (sig == 'tool_req' or sig == 'tool_done' or sig == 'prompt') then
  redis.call('ZADD', lkey, now, lane)
end
redis.call('ZREMRANGEBYSCORE', lkey, '-inf', now - lane_grace)
local subs = redis.call('ZCARD', lkey)

-- ---- derive: a pure function of (counters, freshness) ---------------------
-- Priority order is the whole semantics. awaiting_human outranks everything
-- because a blocked agent that is also mid-tool is blocked, not busy.
local level
if sig == 'discover' then
  -- An agent we have only DISCOVERED is `unknown`, never `idle`. It would be
  -- very easy to call it idle -- an actively working agent fires hooks
  -- constantly, so silence really does suggest rest -- but that is an
  -- INFERENCE, and this machine's whole discipline is that an inference never
  -- wears an observation's clothes. Some CLIs in AGENT_COMMS have no hooks
  -- wired at all, and for those `idle` would simply be wrong.
  --
  -- On a row that already carries an observed state, keep it: this signal then
  -- does nothing but refresh the TTL and the liveness index, which is the
  -- entire point.
  if prev == nil or prev == '' then level = 'unknown' else level = prev end
elseif sig == 'session_end' then
  -- The owner may still host other work; represent a live, sessionless owner.
  level = 'unknown'
elseif sig == 'gone' then
  -- A DIRECT OBSERVATION that the process is no longer in /proc, which is the
  -- one fact no bus consumer can ever learn. Terminal.
  level = 'gone'
elseif sig == 'stale' then
  level = 'stale'
elseif blocked_until > now or gated_until > now then
  -- ONE state name on purpose. Splitting awaiting_human into two would fan out
  -- across five surfaces (tabpaint BELL/RANK, sweep SEVERITY, asmctl COLOR,
  -- the Holocene severity map, claimability) for no gain; the distinction lives
  -- in the `block_kind` field for anything that actually needs it.
  level = 'awaiting_human'
elseif err_ms > 0 and (now - err_ms) < err_grace then
  level = 'failed'
elseif subs > 0 then
  level = 'delegating'
elseif tools > 0 then
  level = 'tool_running'
elseif turn > 0 then
  level = 'working'
elseif sig == 'start' then
  level = 'starting'
else
  level = 'idle'
end

-- A `discover` must never DOWNGRADE what a real hook already established.
-- The sweeper resolves identity from /proc and would otherwise overwrite a
-- richer observed basis (proc-env, agent-env) with the generic `discovered` on
-- every 15s tick. Live facts from /proc -- cwd, pane, pid -- are still
-- refreshed, because those genuinely can change.
local basis_out = s(meta.basis)
if sig == 'discover' and cur['basis'] ~= nil and cur['basis'] ~= ''
   and cur['basis'] ~= 'discovered' then
  basis_out = cur['basis']
end

if meta.hook_activity == true then
  redis.call('HSET', hkey, 'activity_ms', s(now))
  redis.call('HINCRBY', hkey, 'activity_seq', 1)
  redis.call('DEL', string.sub(hkey, 1, #hkey - #'asm:a:' - #scope) .. 'asm:expired:' .. scope)
end

redis.call('HSET', hkey,
  'state', level, 'turn', s(turn), 'tools', s(tools), 'subs', s(subs),
  'blocked_until', s(blocked_until), 'gated_until', s(gated_until),
  'block_kind', (gated_until > now and 'gate') or (blocked_until > now and 'bell') or '',
  'err_ms', s(err_ms), 'last_ms', s(now),
  'scope', scope, 'sv', '1',
  'cli',            s(meta.cli),
  'pid',            s(meta.pid),
  'starttime',      s(meta.starttime),
  'cwd',            s(meta.cwd),
  'basis',          basis_out,
  'zellij_session', s(meta.zellij_session),
  'zellij_pane',    s(meta.zellij_pane),
  -- Never replace previously observed identity with an empty sweep update.
  'correlationid',  (meta.observer == true and (cur['correlationid'] or '')) or (sig == 'session_end' and '') or (s(meta.correlationid) ~= '' and s(meta.correlationid)) or cur['correlationid'] or '',
  'session_id',     (meta.observer == true and (cur['session_id'] or '')) or (sig == 'session_end' and '') or (s(meta.session_id) ~= '' and s(meta.session_id)) or cur['session_id'] or '',
  'last_role',      s(meta.last_role),
  'profile',        s(meta.profile))

-- Every key carries its own TTL. maxmemory-policy is `noeviction` with
-- maxmemory 0 on the box's ONLY Redis, shared with the live nanoleaf wall and
-- Holocene's tooling stats: nothing is ever evicted, so an unbounded key OOMs
-- the server and takes two unrelated systems down with it.
redis.call('EXPIRE', hkey, ttl)
redis.call('EXPIRE', lkey, ttl)
local live_existed = redis.call('EXISTS', live)
redis.call('ZADD', live, now, scope)
-- Per-row cleanup belongs to the sweeper; a shared age window cannot express
-- differing inactivity thresholds without removing valid scope pointers.
if meta.projection_v1 == true then redis.call('PERSIST', live)
elseif live_existed == 0 or redis.call('PTTL', live) ~= -1 then redis.call('EXPIRE', live, ttl) end

-- HOOK TELEMETRY: when did this (cli, event type) pair last actually fire?
--
-- Recorded here rather than derived from Candystore because the hook is the one
-- place that KNOWS what it just published -- no Postgres driver, no credentials,
-- no docker exec, and it stays stdlib-only. One HSET on a bounded hash (5 CLIs x
-- ~10 event types = ~50 fields) inside an EVAL that already costs 0.023ms.
--
-- This is what makes "configured but never fires" observable. A config parser
-- can only catch the failure modes it was taught to look for; absence of traffic
-- catches every reason at once.
-- `seen_key` is a KEY, not a literal, so a test can point it at a throwaway
-- hash. It was hardcoded, and asm:seen is global regardless of which live index
-- a caller passes -- so the suite wrote sweeptest|* fields straight into the
-- telemetry that Holocene reads.
-- `seen_key` may be ABSENT. Redis does not roll back a script's effects when it
-- errors, so atomicity is not transactionality: a long-running caller holding an
-- older call signature (one fewer KEY) made this HSET raise on a nil key AFTER
-- the state write above had already landed. The observed result was a half
-- application -- blocked_until cleared and the board flipped to `idle`, with NO
-- transition recorded, so nothing downstream ever learned of it. Reproduced
-- exactly against the running tab painter, which had started 7 minutes before
-- KEYS[6] was introduced and swallows RedisError silently.
--
-- Degrading to "no telemetry" is the right failure: telemetry is the least
-- important thing this script does, and it must never be able to corrupt the
-- state it is describing.
if seen_key ~= nil and seen_key ~= ''
   and meta.last_role ~= nil and meta.last_role ~= '' and sig ~= 'discover' then
  redis.call('HSET', seen_key, s(meta.cli) .. '|' .. s(meta.last_role), s(now))
  -- Per-PROFILE liveness for Hermes, one field, no roles. The per-CLI matrix
  -- cannot see a single broken PM: `hermes` as a CLI fires constantly because
  -- 21 other profiles work, which is exactly how two PMs (infra, ssbnk) sat
  -- emitting nothing at all without the fleet looking unhealthy.
  if meta.profile ~= nil and meta.profile ~= '' then
    redis.call('HSET', seen_key, 'profile|' .. s(meta.profile), s(now))
  end
  redis.call('EXPIRE', seen_key, 2592000)   -- 30d, refreshed on every write
end
if pidx ~= '' and level ~= 'gone' then redis.call('SET', pidx, scope, 'EX', ttl) end

local function reap()
  redis.call('DEL', hkey, lkey)
  redis.call('ZREM', live, scope)
  if pidx ~= '' and redis.call('GET', pidx) == scope then redis.call('DEL', pidx) end
end

if meta.projection_v1 == true then redis.call('PERSIST', tkey) end
if prev == level then
  -- `gone` is terminal, so reap even on the (rare) repeat observation rather
  -- than leaving a dead row pinned in the table forever.
  if level == 'gone' then reap() end
  return nil
end

local since = num('since')
local held  = 0
if since > 0 then held = now - since end
seq = seq + 1

redis.call('HSET', hkey,
  'prev', prev or '', 'since', s(now), 'prev_held_ms', s(held), 'seq', s(seq))

local tr = {
  scope          = scope,
  from           = prev or 'none',
  to             = level,
  held_ms        = held,
  reason         = sig,
  cli            = s(meta.cli),
  pid            = s(meta.pid),
  cwd            = s(meta.cwd),
  zellij_session = s(meta.zellij_session),
  zellij_pane    = s(meta.zellij_pane),
  basis          = s(meta.basis),
  profile        = s(meta.profile),
  tools          = tools,
  subs           = subs,
  turn           = turn,
  seq            = seq,
  at_ms          = now,
}
local js = cjson.encode(tr)

-- MAXLEN *and* EXPIRE. MAXLEN alone leaves an unbounded number of dead-scope
-- streams; EXPIRE alone leaves one hot scope unbounded.
sk.emit(tkey, maxlen, { 'j', js }, channel, js)
if meta.projection_v1 == true then redis.call('PERSIST', tkey)
else redis.call('EXPIRE', tkey, ttl) end

-- Reap AFTER the edge has been recorded and published, so `->gone` still
-- reaches its handlers on the way out.
if level == 'gone' then reap() end

return js
