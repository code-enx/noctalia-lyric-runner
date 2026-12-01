--!nonstrict
-- Top bar Lyric Runner widget (ui.pixelStream + smart interaction hitboxes).

local width = math.floor(noctalia.getConfig("width") or 500)
local barThickness = noctalia.getSetting("bar.default.thickness") or 31
local barHeight = math.max(24, math.min(36, math.floor(barThickness - 4)))
local showArt = noctalia.getConfig("show_album_art") == true
local hideWhenStopped = noctalia.getConfig("hide_when_stopped") == true

local httpPort = 0
local socketPath = ""
local lastHoverSentMs = 0
local lastHoverX = 0.5
local lastCfgSent = ""
local isVisible = true
local currentTooltip = "Lyric Runner — Waiting for Spotify"

local function pushWidgetConfig(force)
  if httpPort <= 0 then
    return
  end
  local body, _ = noctalia.json.encode({
    width = width,
    height = barHeight,
    show_album_art = showArt,
    hide_when_stopped = hideWhenStopped,
  })
  if not body or (not force and body == lastCfgSent) then
    return
  end
  lastCfgSent = body
  noctalia.http({
    url = "http://127.0.0.1:" .. tostring(httpPort) .. "/config",
    method = "POST",
    headers = { "Content-Type: application/json" },
    body = body,
  }, function(_resp) end)
end

local function sendPointer(eventName, normX, dy)
  if httpPort <= 0 then
    return
  end
  local body, _ = noctalia.json.encode({
    event = eventName,
    x = tonumber(normX) or lastHoverX,
    dy = tonumber(dy) or 0,
  })
  if not body then
    return
  end
  noctalia.http({
    url = "http://127.0.0.1:" .. tostring(httpPort) .. "/pointer",
    method = "POST",
    headers = { "Content-Type: application/json" },
    body = body,
  }, function(resp)
    if not resp.ok or resp.status ~= 200 then
      return
    end
    local data, _ = noctalia.json.decode(resp.body)
    if type(data) ~= "table" then
      return
    end
    if data.action == "open_panel" then
      noctalia.togglePanel("enx/lyric-runner:panel")
    elseif data.action == "offset" and type(data.offset_ms) == "number" then
      noctalia.osd.show("clock", string.format("Sync %+d ms", math.floor(data.offset_ms)))
    end
  end)
end

local function renderWidget()
  if socketPath == "" then
    barWidget.render(ui.row({
      key = "placeholder",
      gap = 6,
      align = "center",
      paddingH = 10,
      height = 32,
      radius = 10,
      fill = "surface_container/0.7",
      onClick = function()
        noctalia.togglePanel("enx/lyric-runner:panel")
      end,
    }, {
      ui.glyph({ name = "music-heart", size = 15, color = "primary" }),
      ui.label({ text = "Lyric Runner", fontSize = 11, color = "on_surface_variant" }),
    }))
    return
  end

  barWidget.render(ui.row({
    key = "wrap",
    align = "center",
    onHover = "onWrapHover",
  }, {
    ui.pixelStream({
      key = "stream-" .. tostring(width) .. "x" .. tostring(barHeight),
      path = socketPath,
      width = width,
      height = barHeight,
      radius = 10,
      onPointerMove = "onStreamMove",
      onPointerDown = "onStreamDown",
      onRightClick = "onStreamRight",
      onPointerCancel = "onStreamLeave",
      onScroll = "onStreamScroll",
    }),
  }))
  barWidget.setTooltip(currentTooltip)
end

local function applySharedState(st)
  if type(st) ~= "table" then
    return
  end
  local newPort = math.floor(st.httpPort or 0)
  local newSock = st.socketPath or ""
  local changed = (newPort ~= httpPort) or (newSock ~= socketPath)
  httpPort = newPort
  socketPath = newSock

  if changed and httpPort > 0 then
    pushWidgetConfig(true)
  end

  local shouldShow = not (hideWhenStopped and not st.running)
  if shouldShow ~= isVisible then
    isVisible = shouldShow
    barWidget.setVisible(isVisible)
  end

  if st.running and st.title ~= "" then
    local tip = st.title
    if st.artist and st.artist ~= "" then
      tip = st.title .. " — " .. st.artist
    end
    if st.source and st.source ~= "" then
      tip = tip .. "\nLyrics: " .. st.source
    end
    if st.offsetMs and st.offsetMs ~= 0 then
      tip = tip .. string.format(" (%+d ms)", st.offsetMs)
    end
    tip = tip .. "\nClick title: Mini Player · Click heart: Like"
    currentTooltip = tip
  else
    currentTooltip = "Lyric Runner — Waiting for Spotify"
  end

  if changed then
    renderWidget()
  else
    barWidget.setTooltip(currentTooltip)
  end
end

noctalia.state.watch("lyric_runner", applySharedState)

function onWrapHover(entered, _key)
  if entered == "false" then
    sendPointer("leave", lastHoverX, 0)
  end
end

function onStreamMove(normX, _normY)
  local x = tonumber(normX) or 0.5
  lastHoverX = x
  local now = noctalia.nowMs()
  if now - lastHoverSentMs < 40 then
    return
  end
  lastHoverSentMs = now
  sendPointer("move", x, 0)
end

function onStreamDown(normX, _normY)
  lastHoverX = tonumber(normX) or lastHoverX
  sendPointer("down", lastHoverX, 0)
end

function onStreamRight(normX, _normY)
  lastHoverX = tonumber(normX) or lastHoverX
  sendPointer("right", lastHoverX, 0)
end

function onStreamLeave()
  sendPointer("leave", lastHoverX, 0)
end

function onStreamScroll(_dx, dy)
  sendPointer("scroll", lastHoverX, tonumber(dy) or 0)
end

function onConfigChanged()
  local newWidth = math.floor(noctalia.getConfig("width") or 500)
  local newArt = noctalia.getConfig("show_album_art") == true
  local newHide = noctalia.getConfig("hide_when_stopped") == true
  local dimsChanged = newWidth ~= width
  width = newWidth
  showArt = newArt
  hideWhenStopped = newHide
  pushWidgetConfig(true)
  if dimsChanged then
    renderWidget()
  end
end

applySharedState(noctalia.state.get("lyric_runner"))
renderWidget()
