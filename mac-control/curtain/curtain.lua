-- Curtain: black out the Mini's displays and block physical keyboard/mouse input,
-- while the session stays logged in, unlocked and awake so agents (Cua Driver) keep working.
--
-- Lift it:  type the secret passphrase blind on the Mini's keyboard (or over Screen Sharing), or
--           run `curtain off` (locally, or over SSH/Tailscale from the phone or MacBook).
-- Arms:     at boot/login, and after IDLE_ARM_SECONDS without physical input.
-- Secure:   while any app holds Secure Input the event tap sees no keystrokes, so the passphrase
--           cannot work: the curtain does not come down, and one that is up lifts itself.
-- Pause:    Option(Alt)+X on the Mini's keyboard, while the curtain is DOWN, stops the idle
--           auto-arm (screen stays on, no curtain); press it again to resume. `curtain pause|resume`
--           does the same from a shell. It never lifts a curtain that is up (the passphrase does).
--
-- This is a deterrent for someone sitting at the Mini, not a security boundary:
-- a forced reboot, Recovery, or an app holding Secure Input can get around it.
-- See mac-control/curtain/README.md.

local M = {}

local HOME = os.getenv("HOME")
local STATE_DIR = HOME .. "/.config/agent-infra"
local SECRET_PATH = STATE_DIR .. "/curtain-secret.json"   -- {salt, hash, len}; written by set-passphrase.sh
local CMD_PATH = STATE_DIR .. "/curtain-cmd"              -- `curtain on|off` writes here
local STATE_PATH = STATE_DIR .. "/curtain-state.json"     -- read by `curtain status`
local IDLE_ARM_SECONDS = 300
local BOOT_ARM_WINDOW_SECONDS = 600
local SECURE_POLL_SECONDS = 3

local log = hs.logger.new("curtain", "info")
local types = hs.eventtap.event.types
local props = hs.eventtap.event.properties

M.active = false
M.paused = false       -- Option+X / `curtain pause`: no idle auto-arm until resumed
M.debug = false        -- true: log the source of every physical-looking event (for calibration)

local canvases = {}
local lastActivity = os.time()   -- last physical / Screen Sharing input (see onEvent)
local buffer = ""
local secret = nil
local tap, idleTimer, watchdog, cmdWatcher, screenWatcher, secureTimer
local secureInput = false    -- some app holds Secure Input
local secureHolder = nil     -- {pid, app} macOS reports: for a background holder, the frontmost app
local lastChange = { at = os.time(), reason = "load" }

-- ---------------------------------------------------------------- helpers

-- Secure Input: macOS hides keystrokes from event taps while any app holds it.
local function readHolder()
  local out = hs.execute("/usr/sbin/ioreg -l -d 1 -w 0") or ""
  local pid = tonumber(out:match('kCGSSessionSecureInputPID"=(%d+)'))
  if not pid then return nil end
  local app = hs.application.applicationForPID(pid)
  return { pid = pid, app = app and app:name() or "unknown" }
end

-- The check is cheap; who holds it (ioreg) is only asked while it is on.
local function checkSecureInput()
  local was, wasPid = secureInput, secureHolder and secureHolder.pid
  secureInput = hs.eventtap.isSecureInputEnabled() == true
  secureHolder = secureInput and readHolder() or nil
  return secureInput, was ~= secureInput or wasPid ~= (secureHolder and secureHolder.pid)
end

local function holderText()
  if not secureHolder then return "unknown app" end
  return secureHolder.app .. ", pid " .. secureHolder.pid
end

local function writeState()
  local f = io.open(STATE_PATH, "w")
  if not f then return end
  f:write(hs.json.encode({
    active = M.active,
    paused = M.paused,
    reason = lastChange.reason,
    changed_at = os.date("!%Y-%m-%dT%H:%M:%SZ", lastChange.at),
    passphrase_set = secret ~= nil,
    tap_enabled = tap ~= nil and tap:isEnabled() or false,
    idle_seconds = os.time() - lastActivity,
    secure_input = secureInput,
    secure_input_pid = secureHolder and secureHolder.pid or nil,
    secure_input_app = secureHolder and secureHolder.app or nil,
  }))
  f:close()
end

local function loadSecret()
  local f = io.open(SECRET_PATH, "r")
  if not f then return nil end
  local raw = f:read("*a"); f:close()
  local ok, t = pcall(hs.json.decode, raw)
  if ok and type(t) == "table" and t.salt and t.hash and tonumber(t.len) then
    t.len = tonumber(t.len)
    return t
  end
  log.e("curtain-secret.json is malformed; ignoring it")
  return nil
end

-- Physical input from a keyboard/mouse attached to the Mini arrives with source PID 0.
-- Synthetic input (Cua Driver, Screen Sharing, scripts) carries the PID of the process
-- that posted it. Calibrate with M.debug = true if a new macOS version changes this.
local function isPhysical(e)
  return e:getProperty(props.eventSourceUnixProcessID) == 0
end

-- ---------------------------------------------------------------- overlay

local function clearCanvases()
  for _, c in ipairs(canvases) do c:delete() end
  canvases = {}
end

local function drawCanvases()
  clearCanvases()
  for _, screen in ipairs(hs.screen.allScreens()) do
    local c = hs.canvas.new(screen:fullFrame())
    c:appendElements({ type = "rectangle", action = "fill",
                       fillColor = { red = 0, green = 0, blue = 0, alpha = 1 } })
    c:level(hs.canvas.windowLevels.screenSaver)
    c:behavior({ "canJoinAllSpaces", "stationary", "ignoresCycle" })
    c:clickActivating(false)
    c:show()
    table.insert(canvases, c)
  end
end

-- ---------------------------------------------------------------- on / off

function M.on(reason)
  if M.active then return "already on" end
  secret = loadSecret()
  if not secret then
    log.w("refusing to arm: no passphrase set (run mac-control/curtain/set-passphrase.sh)")
    writeState()
    return "refused: no passphrase set"
  end
  if checkSecureInput() then
    log.w("refusing to arm: Secure Input is on (" .. holderText() .. "); the passphrase could not be typed")
    writeState()
    return "refused: secure input held by " .. holderText()
  end
  M.active = true
  buffer = ""
  lastChange = { at = os.time(), reason = reason or "manual" }
  drawCanvases()
  log.i("curtain ON (" .. lastChange.reason .. ")")
  writeState()
  return "on"
end

function M.off(reason)
  if not M.active then return "already off" end
  M.active = false
  buffer = ""
  lastChange = { at = os.time(), reason = reason or "manual" }
  clearCanvases()
  log.i("curtain OFF (" .. lastChange.reason .. ")")
  writeState()
  return "off"
end

-- Pause stops only the idle auto-arm. `curtain on` and the boot arm still work, and a curtain
-- that is up stays up: pausing never lifts it.
function M.pause(reason)
  if M.paused then return "already paused" end
  M.paused = true
  log.i("curtain auto-arm PAUSED (" .. (reason or "manual") .. ")")
  hs.alert.show("Curtain paused: screen stays on (Option+X to resume)", 2)
  writeState()
  return "paused"
end

function M.resume(reason)
  if not M.paused then return "already running" end
  M.paused = false
  lastActivity = os.time()   -- the idle countdown starts again from now
  log.i("curtain auto-arm RESUMED (" .. (reason or "manual") .. ")")
  hs.alert.show("Curtain resumed: it comes down after " .. (IDLE_ARM_SECONDS // 60) .. " min idle", 2)
  writeState()
  return "resumed"
end

function M.togglePause(reason)
  if M.paused then return M.resume(reason) end
  return M.pause(reason)
end

-- While Secure Input is on, typing cannot be blocked or read: never leave the person behind a
-- cover they cannot lift. The idle countdown starts when it goes off (their typing is unseen too).
function M.pollSecureInput()
  local on, changed = checkSecureInput()
  if on then
    lastActivity = os.time()
    if M.active then
      log.w("Secure Input turned on (" .. holderText() .. "): lifting")
      M.off("secure_input")   -- writes the state
      return
    end
  end
  if changed then writeState() end
end

function M.status()
  checkSecureInput()
  writeState()
  return hs.json.encode({ active = M.active, paused = M.paused, reason = lastChange.reason,
                          passphrase_set = loadSecret() ~= nil,
                          tap_enabled = tap ~= nil and tap:isEnabled() or false,
                          secure_input = secureInput,
                          secure_input_pid = secureHolder and secureHolder.pid or nil,
                          secure_input_app = secureHolder and secureHolder.app or nil })
end

-- ---------------------------------------------------------------- input gate

local function checkPassphrase()
  if not secret or #buffer < secret.len then return end
  local candidate = buffer:sub(-secret.len)
  if hs.hash.SHA256(secret.salt .. candidate) == secret.hash then
    M.off("passphrase")
  end
end

local watched = {}
for _, name in ipairs({
  "keyDown", "keyUp", "flagsChanged",
  "leftMouseDown", "leftMouseUp", "rightMouseDown", "rightMouseUp",
  "otherMouseDown", "otherMouseUp", "mouseMoved",
  "leftMouseDragged", "rightMouseDragged", "otherMouseDragged",
  "scrollWheel", "systemDefined", "gesture", "magnify", "swipe", "rotate",
  "smartMagnify", "pressure", "tabletPointer", "tabletProximity",
}) do
  if types[name] then table.insert(watched, types[name]) end
end

-- Activity that should hold the curtain up = physical input, plus anything else that reaches this
-- tap (e.g. Screen Sharing) EXCEPT Cua Driver. Cua's pid-targeted input normally bypasses the tap;
-- its desktop-level input does not, so exclude it by bundle id. hs.host.idleTime() is not used
-- because agent input can reset the system idle timer.
local pidIsCua = {}
local function fromCua(pid)
  if pid == nil or pid == 0 then return false end
  if pidIsCua[pid] == nil then
    local app = hs.application.applicationForPID(pid)
    pidIsCua[pid] = (app ~= nil and app:bundleID() == "com.trycua.driver") or false
  end
  return pidIsCua[pid]
end

-- Screen Sharing (VNC) input is posted by Apple's Remote Management processes (ScreensharingAgent,
-- screensharingd), which run from /System/Library/CoreServices/RemoteManagement/. A viewer only gets
-- there after logging in with the Mac's own password, so its keys count like the Mini's keyboard:
-- they can type the passphrase and Option+X, and they are swallowed while the curtain is up.
local pidIsRemote = {}
local function fromScreenSharing(pid)
  if pid == nil or pid == 0 then return false end
  if pidIsRemote[pid] == nil then
    local out = hs.execute("/bin/ps -p " .. math.floor(pid) .. " -o comm=") or ""
    pidIsRemote[pid] = out:find("/CoreServices/RemoteManagement/", 1, true) ~= nil
  end
  return pidIsRemote[pid]
end

local function onEvent(e)
  local pid = e:getProperty(props.eventSourceUnixProcessID)
  local physical = isPhysical(e) or fromScreenSharing(pid)
  if physical or not fromCua(pid) then
    lastActivity = os.time()
  end
  if M.debug and e:getType() ~= types.mouseMoved then
    local f = io.open(STATE_DIR .. "/curtain-debug.log", "a")
    if f then
      f:write(string.format("%s type=%d pid=%s state=%s physical=%s\n", os.date("%H:%M:%S"),
        e:getType(), tostring(e:getProperty(props.eventSourceUnixProcessID)),
        tostring(e:getProperty(props.eventSourceStateID)), tostring(physical)))
      f:close()
    end
  end
  -- Option+X (exactly Option, no other modifier) from the Mini's own keyboard toggles the pause.
  -- Only while the curtain is down: when it is up, every physical key is swallowed below.
  if not M.active and physical and e:getType() == types.keyDown
      and e:getKeyCode() == hs.keycodes.map["x"] then
    local f = e:getFlags()
    if f.alt and not (f.cmd or f.ctrl or f.shift or f.fn) then
      if (e:getProperty(props.keyboardEventAutorepeat) or 0) == 0 then
        M.togglePause("Option+X")
      end
      return true                                           -- don't type "≈"
    end
  end
  if not M.active or not physical then return false end   -- pass through
  if e:getType() == types.keyDown then
    local ch = e:getCharacters(false)
    if ch and #ch == 1 and ch:byte() >= 32 and ch:byte() < 127 then
      buffer = (buffer .. ch):sub(-128)
      checkPassphrase()
    elseif e:getKeyCode() == hs.keycodes.map["delete"] then
      buffer = buffer:sub(1, -2)
    end
  end
  return true                                               -- swallow physical input
end

-- ---------------------------------------------------------------- start

function M.start()
  hs.fs.mkdir(STATE_DIR)
  secret = loadSecret()

  -- Never let the display sleep or the screen saver start: either would engage the
  -- lock screen, and Cua cannot act behind the lock screen.
  hs.caffeinate.set("displayIdle", true, true)
  hs.caffeinate.set("systemIdle", true, true)

  tap = hs.eventtap.new(watched, onEvent)
  tap:start()

  -- macOS disables a slow tap; turn it back on.
  watchdog = hs.timer.doEvery(5, function()
    if tap and not tap:isEnabled() then
      log.w("event tap was disabled; re-enabling")
      tap:start()
    end
  end)

  secureTimer = hs.timer.doEvery(SECURE_POLL_SECONDS, M.pollSecureInput)

  -- Auto-arm after IDLE_ARM_SECONDS without physical (or Screen Sharing) input.
  idleTimer = hs.timer.doEvery(15, function()
    if not M.active and not M.paused and (os.time() - lastActivity) >= IDLE_ARM_SECONDS then
      M.on("idle")
    end
    writeState()
  end)

  -- `curtain on|off` from a shell (also over SSH) writes the command file.
  local f = io.open(CMD_PATH, "a"); if f then f:close() end
  cmdWatcher = hs.pathwatcher.new(CMD_PATH, function()
    local h = io.open(CMD_PATH, "r"); if not h then return end
    local cmd = (h:read("*l") or ""):gsub("%s+", ""); h:close()
    if cmd == "on" then M.on("remote")
    elseif cmd == "off" then M.off("remote")
    elseif cmd == "pause" then M.pause("remote")
    elseif cmd == "resume" then M.resume("remote")
    elseif cmd == "debug" then
      -- log event sources (never key characters) for 120 s, to calibrate isPhysical()
      M.debug = true
      hs.timer.doAfter(120, function() M.debug = false end)
    end
    local w = io.open(CMD_PATH, "w"); if w then w:close() end
  end):start()

  screenWatcher = hs.screen.watcher.new(function()
    if M.active then drawCanvases() end
  end):start()

  M.pollSecureInput()

  -- Arm right away if we're starting shortly after boot (auto-login).
  local ok, boot = pcall(hs.execute, "sysctl -n kern.boottime | sed -E 's/.*sec = ([0-9]+).*/\\1/'")
  local bootTime = ok and tonumber(boot) or nil
  if bootTime and (os.time() - bootTime) < BOOT_ARM_WINDOW_SECONDS then
    M.on("boot")
  end
  writeState()
  log.i("curtain loaded; passphrase " .. (secret and "set" or "NOT set"))
end

return M
