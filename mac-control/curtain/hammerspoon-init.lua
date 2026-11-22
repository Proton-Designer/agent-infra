-- ~/.hammerspoon/init.lua (installed by mac-control/curtain/install.sh)
-- Loads the curtain from the agent-infra repo.
hs.autoLaunch(true)
hs.dockIcon(false)
hs.menuIcon(true)
hs.consoleOnTop(false)
hs.automaticallyCheckForUpdates(false)   -- version is pinned; upgrade on purpose

package.path = "__REPO__/mac-control/curtain/?.lua;" .. package.path
curtain = require("curtain")
curtain.start()
