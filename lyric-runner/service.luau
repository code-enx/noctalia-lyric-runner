--!nonstrict
-- Background service for enx/lyric-runner:
--   1. Launches and supervises daemon.py
--   2. Pushes Noctalia theme palette & plugin settings to daemon.py
--   3. Publishes runtime endpoint & lightweight state to widget.luau and panel.luau

local dataDir = ""
local cacheDir = ""
local pluginDir = ""
local runtimeFile = ""

local httpPort = 0
local socketPath = ""
local daemonPid = 0
local startingDaemon = false
local startAttempts = 0
local lastConfigHash = ""
local lastPollMs = 0

do
  local dir, _err = noctalia.pluginDataDir()
  dataDir = dir or noctalia.expandPath("~/.local/state/noctalia/plugins/data/lyric-runner")
  noctalia.mkdirAll(dataDir)
  cacheDir = noctalia.expandPath("~/.cache/noctalia/lyric-runner")
  noctalia.mkdirAll(cacheDir)
  pluginDir = noctalia.pluginDir() or ""
  runtimeFile = dataDir .. "/runtime.json"
end

local function paletteColors()
  return {
    primary = noctalia.getColor("primary") or "#89B4FA",
    secondary = noctalia.getColor("secondary") or "#CBA6F7",
    on_surface = noctalia.getColor("on_surface") or "#F2F4F8",
    on_surface_variant = noctalia.getColor("on_surface_variant") or "#A6ADC8",
    surface_container = noctalia.getColor("surface_container") or "#1E1E2E",
  }
end

local function pushConfig(force)
  if httpPort <= 0 then
    return
  end
  local clientId = noctalia.getConfig("spotify_client_id") or ""
  local heartMode = noctalia.getConfig("heart_color_mode") or "rose"
  local fallback = noctalia.getConfig("use_desktop_fallback")
  if fallback == nil then
    fallback = true
  end
  local colors = paletteColors()

  local payload, err = noctalia.json.encode({
    spotify_client_id = clientId,
    heart_color_mode = heartMode,
    use_desktop_fallback = fallback,
    colors = colors,
  })
  if not payload then
    noctalia.log("lyric-runner encode config failed: " .. tostring(err))
    return
  end

  if not force and payload == lastConfigHash then
    return
  end
  lastConfigHash = payload

  noctalia.http({
    url = "http://127.0.0.1:" .. tostring(httpPort) .. "/config",
    method = "POST",
    headers = { "Content-Type: application/json" },
    body = payload,
  }, function(_resp) end)
end

local function publishRuntime(extra)
  local prev = noctalia.state.get("lyric_runner") or {}
  local nextState = {
    httpPort = httpPort,
    socketPath = socketPath,
    running = extra and extra.running or prev.running or false,
    status = extra and extra.status or prev.status or "Stopped",
    title = extra and extra.title or prev.title or "",
    artist = extra and extra.artist or prev.artist or "",
    source = extra and extra.source or prev.source or "",
    liked = if extra and extra.liked ~= nil then extra.liked else (prev.liked or false),
    offsetMs = extra and extra.offsetMs or prev.offsetMs or 0,
    hideWhenStopped = if extra and extra.hideWhenStopped ~= nil then extra.hideWhenStopped else (prev.hideWhenStopped or false),
  }
  noctalia.state.set("lyric_runner", nextState)
end

local function spawnDaemon()
  if startingDaemon or pluginDir == "" then
    return
  end
  startingDaemon = true
  startAttempts += 1
  local script = pluginDir .. "/daemon.py"
  noctalia.log("lyric-runner: starting daemon " .. script)
  -- Launch detached daemon in background
  local cmd = string.format(
    'QT_QPA_PLATFORM=offscreen nohup python3 %q %q %q </dev/null >/tmp/noctalia-lyric-runner.log 2>&1 &',
    script,
    dataDir,
    cacheDir
  )
  noctalia.runAsync(cmd, function(_res)
    startingDaemon = false
  end, 5000)
end

local function readRuntimeFile()
  local content, _ = noctalia.readFile(runtimeFile)
  if not content or content == "" then
    return nil
  end
  local decoded, _ = noctalia.json.decode(content)
  if type(decoded) ~= "table" then
    return nil
  end
  return decoded
end

local function pollDaemon()
  if httpPort <= 0 then
    local rt = readRuntimeFile()
    if rt and type(rt.http_port) == "number" and rt.http_port > 0 then
      local candidatePort = math.floor(rt.http_port)
      noctalia.http({
        url = "http://127.0.0.1:" .. tostring(candidatePort) .. "/health",
        method = "GET",
      }, function(resp)
        if resp.ok and resp.status == 200 then
          httpPort = candidatePort
          socketPath = rt.socket_path or ""
          daemonPid = math.floor(rt.pid or 0)
          publishRuntime(nil)
          pushConfig(true)
        else
          httpPort = 0
          spawnDaemon()
        end
      end)
    else
      spawnDaemon()
    end
    return
  end

  local now = noctalia.nowMs()
  if now - lastPollMs < 900 then
    return
  end
  lastPollMs = now

  -- Keep palette synced (wallust / dark-light theme switches)
  pushConfig(false)

  noctalia.http({
    url = "http://127.0.0.1:" .. tostring(httpPort) .. "/state",
    method = "GET",
  }, function(resp)
    if not resp.ok or resp.status ~= 200 then
      httpPort = 0
      socketPath = ""
      publishRuntime(nil)
      return
    end
    local snap, _ = noctalia.json.decode(resp.body)
    if type(snap) ~= "table" then
      return
    end
    if type(snap.socket_path) == "string" and snap.socket_path ~= "" then
      socketPath = snap.socket_path
    end
    local lyr = snap.lyrics or {}
    publishRuntime({
      running = snap.running == true,
      status = snap.status or "Stopped",
      title = snap.title or "",
      artist = snap.artist or "",
      source = lyr.source or "",
      liked = snap.liked == true,
      offsetMs = lyr.offset_ms or 0,
      hideWhenStopped = snap.hide_when_stopped == true,
    })
  end)
end

noctalia.setUpdateInterval(600)

function update()
  pollDaemon()
end

function onConfigChanged()
  pushConfig(true)
end

function onEnable()
  pollDaemon()
end

function onExit(_signal, reason)
  if daemonPid > 0 and (reason == "disable" or reason == "uninstall" or reason == "shutdown" or reason == "reload") then
    noctalia.runAsync({ "kill", "-TERM", tostring(daemonPid) })
  end
end

pollDaemon()
