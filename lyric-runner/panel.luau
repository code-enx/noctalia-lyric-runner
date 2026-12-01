--!nonstrict
-- Compact Spotify mini-player dropdown:
--   Cover + Song Name + Artist Name + Like + Previous + Play/Pause + Next

local httpPort = 0
local snap = nil
local pollInFlight = false

local function formatMs(ms)
  local totalSec = math.max(0, math.floor((ms or 0) / 1000))
  local m = math.floor(totalSec / 60)
  local s = totalSec % 60
  return string.format("%d:%02d", m, s)
end

local function postAction(payload, onDone)
  if httpPort <= 0 then
    return
  end
  local body, _ = noctalia.json.encode(payload)
  if not body then
    return
  end
  noctalia.http({
    url = "http://127.0.0.1:" .. tostring(httpPort) .. "/action",
    method = "POST",
    headers = { "Content-Type: application/json" },
    body = body,
  }, function(resp)
    if onDone and resp.ok then
      local data, _ = noctalia.json.decode(resp.body)
      onDone(data)
    end
  end)
end

local render

local function fetchState()
  if httpPort <= 0 or pollInFlight then
    return
  end
  pollInFlight = true
  noctalia.http({
    url = "http://127.0.0.1:" .. tostring(httpPort) .. "/state",
    method = "GET",
  }, function(resp)
    pollInFlight = false
    if resp.ok and resp.status == 200 then
      local data, _ = noctalia.json.decode(resp.body)
      if type(data) == "table" then
        snap = data
        render()
      end
    end
  end)
end

render = function()
  local s = snap or { running = false, status = "Stopped", title = "", artist = "", position_ms = 0, length_ms = 0, liked = false }

  local artNode
  if s.art_path and s.art_path ~= "" then
    artNode = ui.image({
      key = "art",
      path = s.art_path,
      width = 58,
      height = 58,
      radius = 10,
      fit = "cover",
    })
  else
    artNode = ui.row({
      key = "art-ph",
      width = 58,
      height = 58,
      radius = 10,
      fill = "surface_container_high",
      align = "center",
      justify = "center",
    }, {
      ui.glyph({ name = "music", size = 22, color = "primary" }),
    })
  end

  local titleText = (s.title and s.title ~= "") and s.title or "Nothing Playing"
  local artistText = (s.artist and s.artist ~= "") and s.artist or "Spotify"
  local liked = s.liked == true

  panel.render(ui.row({ key = "card", gap = 12, padding = 4, align = "center", flexGrow = 1 }, {
    artNode,
    ui.column({ key = "meta", flexGrow = 1, gap = 1 }, {
      ui.label({
        text = titleText,
        fontSize = 13.5,
        fontWeight = "bold",
        color = "on_surface",
        maxLines = 2,
      }),
      ui.label({
        text = artistText,
        fontSize = 12,
        color = "primary",
        maxLines = 1,
      }),
      ui.label({
        text = formatMs(s.position_ms) .. " / " .. formatMs(s.length_ms),
        fontSize = 11,
        color = "on_surface_variant",
      }),
    }),
    ui.row({ key = "ctrls", gap = 4, align = "center" }, {
      ui.button({
        key = "heart-btn",
        glyph = liked and "heart-filled" or "heart",
        glyphSize = 17,
        variant = liked and "primary" or "ghost",
        controlSize = "sm",
        tooltip = liked and "Remove from Liked Songs" or "Save to Liked Songs",
        onClick = function()
          postAction({ action = "toggle_like" }, function() fetchState() end)
        end,
      }),
      ui.button({
        key = "prev-btn",
        glyph = "player-track-prev",
        glyphSize = 15,
        variant = "ghost",
        controlSize = "sm",
        tooltip = "Previous",
        onClick = function()
          postAction({ action = "prev" }, function() fetchState() end)
        end,
      }),
      ui.button({
        key = "play-btn",
        glyph = s.status == "Playing" and "player-pause" or "player-play",
        glyphSize = 16,
        variant = "outline",
        controlSize = "sm",
        tooltip = "Play / Pause",
        onClick = function()
          postAction({ action = "play_pause" }, function() fetchState() end)
        end,
      }),
      ui.button({
        key = "next-btn",
        glyph = "player-track-next",
        glyphSize = 15,
        variant = "ghost",
        controlSize = "sm",
        tooltip = "Next",
        onClick = function()
          postAction({ action = "next" }, function() fetchState() end)
        end,
      }),
    }),
  }))
end

local function onShared(st)
  if type(st) == "table" and type(st.httpPort) == "number" and st.httpPort > 0 then
    httpPort = math.floor(st.httpPort)
  end
end

noctalia.state.watch("lyric_runner", onShared)
noctalia.setUpdateInterval(300)

function onOpen(_context)
  onShared(noctalia.state.get("lyric_runner"))
  fetchState()
  render()
end

function update()
  if httpPort <= 0 then
    onShared(noctalia.state.get("lyric_runner"))
  end
  fetchState()
end

onShared(noctalia.state.get("lyric_runner"))
render()
