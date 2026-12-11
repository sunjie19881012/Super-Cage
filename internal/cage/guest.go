package cage

import (
	"al.essio.dev/pkg/shellescape"
	"crypto/sha256"
	_ "embed"
	"encoding/json"
	"fmt"
	"strings"
	"sync"

	"github.com/sylvinus/agent-vm/internal/agentcatalog"
	"github.com/sylvinus/agent-vm/internal/diagnostics"
	"github.com/sylvinus/agent-vm/internal/version"
)

//go:embed guest-setup.sh
var guestDependencies string

//go:embed tailnet-client.mjs
var tailnetClient string

func tailnetClientScript() string {
	return "sudo tee /usr/local/lib/tailnet-client.mjs >/dev/null <<'CAGE_TAILNET_CLIENT'\n" + tailnetClient + "\nCAGE_TAILNET_CLIENT\n"
}

//go:embed ubuntu-browser.sh
var ubuntuBrowser string

//go:embed guest-services.sh
var guestServices string

//go:embed guest-wait-services.py
var guestWaitServices string

//go:embed claude-account.py
var claudeAccountHelper string

//go:embed agent-runtime.py
var AgentRuntimeHelper string

//go:embed client_runtime.py
var ClientRuntimeHelper string

//go:embed codex-account.py
var codexAccountHelper string

func clientRuntimeScript() string {
	return "sudo tee /usr/local/bin/client_runtime.py >/dev/null <<'CLIENT_RUNTIME'\n" + ClientRuntimeHelper + "\nCLIENT_RUNTIME\nsudo chmod 0644 /usr/local/bin/client_runtime.py\n"
}

// The selectable CLI catalog travels with provisioning, separately from the
// guest component revision. A catalog edit alone must not close the network gate.
func guestUpgradeCatalogScript() string {
	catalog, err := json.Marshal(agentcatalog.BuiltIn())
	if err != nil {
		panic(err)
	}
	return "sudo install -d -m 0755 /usr/local/share/cage\nsudo tee /usr/local/share/cage/cli-upgrades.json >/dev/null <<'CAGE_UPGRADE_CATALOG'\n" + string(catalog) + "\nCAGE_UPGRADE_CATALOG\n"
}

func agentRuntimeScript() string {
	return "sudo tee /usr/local/bin/cage-agent-runtime >/dev/null <<'CAGE_CLI_RUNTIME'\n" + AgentRuntimeHelper + "\nCAGE_CLI_RUNTIME\nsudo chmod 0755 /usr/local/bin/cage-agent-runtime\n" +
		"sudo install -d -m 0755 /usr/local/share/cage\nsudo tee /usr/local/share/cage/upgrade-claude.sh >/dev/null <<'CAGE_UPGRADE_CLAUDE'\nset -euo pipefail\n" + toolInstallFunctions() + "\ncage_install_tool claude\nCAGE_UPGRADE_CLAUDE\n" +
		`sudo tee /usr/local/bin/cage-agent >/dev/null <<'CAGE_UPGRADE_MENU'
#!/bin/sh
case "$1" in
  upgrade|route) exec /usr/local/bin/cage-agent-runtime "$@" ;;
  ''|help|-h|--help) printf '%s\n' 'Usage: cage-agent upgrade [agent-id]' '       cage-agent route {status|magpie|cage|revoke} <agent> [-- <launch-options>]' ;;
  *) echo 'Usage: cage-agent upgrade [agent-id]' >&2; exit 2 ;;
esac
CAGE_UPGRADE_MENU
sudo chmod 0755 /usr/local/bin/cage-agent
`
}

func claudeAccountScript() string {
	return clientRuntimeScript() + agentRuntimeScript() +
		`sudo python3 -I -c 'import runpy; runpy.run_path("/usr/local/bin/client_runtime.py")["install_claude_policy"]()'` + "\n" +
		"sudo tee /usr/local/bin/cage-claude-account >/dev/null <<'CAGE_CLAUDE_ACCOUNT'\n" + claudeAccountHelper + "\nCAGE_CLAUDE_ACCOUNT\nsudo chmod 0755 /usr/local/bin/cage-claude-account\n" +
		`sudo install -d -m 0755 /usr/local/lib/cage-claude-bin
sudo tee /usr/local/lib/cage-claude-bin/claude >/dev/null <<'CAGE_CLAUDE_SHIM'
#!/bin/sh
exec /usr/local/bin/cage-claude-account run "$CAGE_CLAUDE_ACCOUNT_ID" "$@"
CAGE_CLAUDE_SHIM
sudo chmod 0755 /usr/local/lib/cage-claude-bin/claude
sudo tee /etc/profile.d/cage-claude.sh >/dev/null <<'CAGE_CLAUDE_FUNCTION'
# A plain claude typed in any guest shell (Herdr included) starts on the
# account Super Cage schedules for new sessions; see cage-claude-account auto.
claude() {
  if [ "${CAGE_CLAUDE_ACCOUNT_ID:-}" = default ] && [ "${CAGE_ACCOUNT_SCHEDULING:-}" = off ]; then
    /usr/local/bin/cage-claude-account auto "$@"
  elif [ -n "${CAGE_CLAUDE_ACCOUNT_ID:-}" ]; then
    command claude "$@"
  elif [ -n "${CAGE_ORCA_SHIM_DIR:-}" ] && [ -x "$CAGE_ORCA_SHIM_DIR/claude" ]; then
    "$CAGE_ORCA_SHIM_DIR/claude" "$@"
  elif [ -x "$HOME/.local/share/cage/auto-shims/claude" ]; then
    "$HOME/.local/share/cage/auto-shims/claude" "$@"
  else
    /usr/local/bin/cage-claude-account auto "$@"
  fi
}
CAGE_CLAUDE_FUNCTION
for rc in /etc/zsh/zshenv /etc/bash.bashrc; do
  if [ -f "$rc" ] && ! grep -qs '/etc/profile.d/cage-claude.sh' "$rc"; then
    echo '[ -r /etc/profile.d/cage-claude.sh ] && . /etc/profile.d/cage-claude.sh' | sudo tee -a "$rc" >/dev/null
  fi
done
`
}

// The Codex helper reuses client_runtime.py installed by claudeAccountScript.
// Its shim scopes codex invocations in a Codex terminal to the selected
// account's private CODEX_HOME.
func codexAccountScript() string {
	return "sudo tee /usr/local/bin/cage-codex-account >/dev/null <<'CAGE_CODEX_ACCOUNT'\n" + codexAccountHelper + "\nCAGE_CODEX_ACCOUNT\nsudo chmod 0755 /usr/local/bin/cage-codex-account\n" +
		`sudo install -d -m 0755 /usr/local/lib/cage-codex-bin
sudo tee /usr/local/lib/cage-codex-bin/codex >/dev/null <<'CAGE_CODEX_SHIM'
#!/bin/sh
exec /usr/local/bin/cage-codex-account run "$CAGE_CODEX_ACCOUNT_ID" "$@"
CAGE_CODEX_SHIM
sudo chmod 0755 /usr/local/lib/cage-codex-bin/codex
sudo tee /etc/profile.d/cage-codex.sh >/dev/null <<'CAGE_CODEX_FUNCTION'
# A plain codex typed in any guest shell (Herdr/Orca included) starts on the
# account Super Cage schedules for new sessions; see cage-codex-account auto.
codex() {
  if [ -n "${CAGE_CODEX_ACCOUNT_ID:-}" ]; then
    command codex "$@"
  elif [ -n "${CAGE_ORCA_SHIM_DIR:-}" ] && [ -x "$CAGE_ORCA_SHIM_DIR/codex" ]; then
    "$CAGE_ORCA_SHIM_DIR/codex" "$@"
  elif [ -x "$HOME/.local/share/cage/auto-shims/codex" ]; then
    "$HOME/.local/share/cage/auto-shims/codex" "$@"
  elif [ -e "$HOME/.local/share/cage/codex-accounts/launch.json" ]; then
    /usr/local/bin/cage-codex-account auto "$@"
  else
    command codex "$@"
  fi
}
CAGE_CODEX_FUNCTION
sudo tee /etc/profile.d/cage-auto-shims.sh >/dev/null <<'CAGE_AUTO_SHIMS'
# Keep Super Cage's universal CLI auto-scheduling shims (and any Orca explicit
# override shims) ahead of standard PATH across bash, zsh, Herdr, SSH and Orca.
if [ -d "$HOME/.local/share/cage/auto-shims" ]; then
  case ":$PATH:" in
    *":$HOME/.local/share/cage/auto-shims:"*) ;;
    *) export PATH="$HOME/.local/share/cage/auto-shims:$PATH" ;;
  esac
fi
if [ -n "${CAGE_ORCA_SHIM_DIR:-}" ] && [ -d "$CAGE_ORCA_SHIM_DIR" ]; then
  export PATH="$CAGE_ORCA_SHIM_DIR:$PATH"
fi
CAGE_AUTO_SHIMS
for rc in /etc/zsh/zshenv /etc/bash.bashrc; do
  if [ -f "$rc" ] && ! grep -qs '/etc/profile.d/cage-codex.sh' "$rc"; then
    echo '[ -r /etc/profile.d/cage-codex.sh ] && . /etc/profile.d/cage-codex.sh' | sudo tee -a "$rc" >/dev/null
  fi
  if [ -f "$rc" ] && ! grep -qs '/etc/profile.d/cage-auto-shims.sh' "$rc"; then
    echo '[ -r /etc/profile.d/cage-auto-shims.sh ] && . /etc/profile.d/cage-auto-shims.sh' | sudo tee -a "$rc" >/dev/null
  fi
done
`
}

//go:embed guest-audio.sh
var guestAudio string

//go:embed guest-memory.sh
var guestMemory string

//go:embed resource-governor.py
var resourceGovernor string

// guestMemoryScript sets up the compressed swap area and the memory
// priorities of the guest (resource-allocation.md, level C). Both are skipped
// in containers, whose memory belongs to the container cgroup. The governor
// fails open: without it, or on a guest without the unified cgroup
// hierarchy, the guest runs as before.
func guestMemoryScript() string {
	return guestMemory + "\nif ! systemd-detect-virt --container --quiet; then\n" +
		"sudo tee /usr/local/lib/cage-resource-governor.py >/dev/null <<'CAGE_RESOURCE_GOVERNOR'\n" + resourceGovernor + "\nCAGE_RESOURCE_GOVERNOR\n" + `sudo tee /etc/systemd/system/cage-resource-governor.service >/dev/null <<'UNIT'
[Unit]
Description=Claude Cage memory priorities
After=systemd-user-sessions.service
[Service]
Type=simple
# The state the probe reads is root's; the limits the probe writes are the
# probe user's, and the governor clamps every value it reads there.
ExecStartPre=/usr/bin/install -d -o root -g root -m 0755 /run/cage-resources
ExecStartPre=/usr/bin/install -d -o cage -g cage -m 0755 /run/cage-resources/in
# The two accounts, rendered with the environment's own names like every
# other account reference; the governor never guesses them.
Environment=CAGE_SESSION_USER=cage
Environment=CAGE_BROWSER_USER=cage-browser
ExecStart=/usr/bin/python3 -I /usr/local/lib/cage-resource-governor.py
ExecStopPost=/usr/bin/python3 -I /usr/local/lib/cage-resource-governor.py --reset
OOMScoreAdjust=-900
MemoryMin=32M
CPUWeight=200
Restart=on-failure
RestartSec=5
[Install]
WantedBy=multi-user.target
UNIT
sudo systemctl daemon-reload
sudo systemctl enable cage-resource-governor.service >/dev/null
if ! sudo systemctl restart cage-resource-governor.service; then
  printf 'Memory priorities unavailable; the environment runs without them.\n' >&2
fi
fi
`
}

//go:embed novnc-patch.py
var novncPatch string

//go:embed clipboard.js
var clipboardJS string

//go:embed browser-vault.mjs
var browserVault string

//go:embed browser-agent.mjs
var browserAgent string

//go:embed browser-visibility.mjs
var browserVisibility string

//go:embed browser-wheel.mjs
var browserWheel string

//go:embed display-density.mjs
var displayDensity string

//go:embed display-governor.py
var displayGovernor string

func displayGovernorScript() string {
	return "sudo tee /usr/local/bin/cage-display-governor >/dev/null <<'CAGE_DISPLAY_GOVERNOR'\n" + displayGovernor + "\nCAGE_DISPLAY_GOVERNOR\nsudo chmod 0755 /usr/local/bin/cage-display-governor\n"
}

//go:embed browser-phone.mjs
var phoneBrowser string

//go:embed browser-phone-network.mjs
var phoneBrowserNetwork string

//go:embed browser-private.mjs
var browserPrivate string

//go:embed browser-cookies.mjs
var browserCookies string

//go:embed browser-data.mjs
var browserData string

//go:embed browser-data-profile.mjs
var browserDataProfile string

//go:embed browser-data-storage.mjs
var browserDataStorage string

//go:embed browser-extensions.mjs
var browserExtensions string

//go:embed browser-extension-archive.py
var browserExtensionArchive string

//go:embed browser-clipboard.mjs
var browserClipboard string

//go:embed split-extension/manifest.json
var splitManifest string

//go:embed split-extension/control.html
var splitPage string

//go:embed split-extension/settings.html
var browserSettingsPage string

//go:embed split-extension/control.js
var splitControl string

//go:embed split-extension/data.js
var splitData string

func splitExtensionScript() string {
	return "split_directory=/usr/local/lib/cage-split\nif cage_is_ubuntu; then split_directory=/var/snap/chromium/common/workbench-extension; fi\nsudo install -d -m 0755 \"$split_directory\"\n" +
		"sudo tee \"$split_directory\"/manifest.json >/dev/null <<'CAGE_MANIFEST'\n" + splitManifest + "\nCAGE_MANIFEST\n" +
		"sudo tee \"$split_directory\"/control.html >/dev/null <<'CAGE_HTML'\n" + splitPage + "\nCAGE_HTML\n" +
		"sudo tee \"$split_directory\"/settings.html >/dev/null <<'CAGE_SETTINGS_HTML'\n" + browserSettingsPage + "\nCAGE_SETTINGS_HTML\n" +
		"sudo tee \"$split_directory\"/control.js >/dev/null <<'CAGE_CONTROL'\n" + splitControl + "\nCAGE_CONTROL\n" +
		"sudo tee \"$split_directory\"/data.js >/dev/null <<'CAGE_DATA'\n" + splitData + "\nCAGE_DATA\n"
}

func browserClipboardScript() string {
	return sharedClipboardScript() + "sudo tee /usr/local/lib/browser-clipboard.mjs >/dev/null <<'CAGE_BROWSER_CLIPBOARD'\n" + browserClipboard + "\nCAGE_BROWSER_CLIPBOARD\n"
}

//go:embed browser-audit.mjs
var browserAudit string

//go:embed device-observation.mjs
var deviceObservation string

func deviceObservationScript() string {
	return "sudo tee /usr/local/lib/device-observation.mjs >/dev/null <<'CAGE_DEVICE_OBSERVATION'\n" + deviceObservation + "\nCAGE_DEVICE_OBSERVATION\n"
}

//go:embed browser-downloads.mjs
var browserDownloads string

//go:embed browser-uploads.mjs
var browserUploads string

//go:embed editor-migrate.py
var editorMigrate string

//go:embed save-download.py
var saveDownload string

//go:embed image-input.py
var imageInput string

//go:embed desktop-files.py
var desktopFiles string

// DesktopFileReceiver shares the same bounded attachment writer with native
// guests. Its --save-file mode uses only Python's standard library.
func DesktopFileReceiver() string { return desktopFiles }

//go:embed desktop-downloads.py
var desktopDownloads string

//go:embed native-ime.py
var nativeIME string

//go:embed native-ime-session.sh
var nativeIMESession string

//go:embed native-input.mjs
var nativeInputClient string

func nativeInputScript() string {
	return "\nsudo tee /usr/local/bin/cage-native-input >/dev/null <<'CAGE_NATIVE_INPUT'\n" + nativeIME + "\nCAGE_NATIVE_INPUT\nsudo chmod 0755 /usr/local/bin/cage-native-input\n" +
		"sudo tee /usr/local/bin/cage-input-session >/dev/null <<'CAGE_INPUT_SESSION'\n" + nativeIMESession + "\nCAGE_INPUT_SESSION\nsudo chmod 0755 /usr/local/bin/cage-input-session\n" +
		"sudo tee /usr/local/lib/native-input.mjs >/dev/null <<'CAGE_INPUT_CLIENT'\n" + nativeInputClient + "\nCAGE_INPUT_CLIENT\n" +
		"printf 'cage-browser ALL=(cage) NOPASSWD: /usr/local/bin/cage-native-input --request, /usr/local/bin/cage-native-input --relay\\n' | sudo tee /etc/sudoers.d/cage-input >/dev/null\nsudo chmod 0440 /etc/sudoers.d/cage-input\n"
}

func fileInputScript() string {
	return "\nsudo tee /usr/local/bin/cage-desktop-files >/dev/null <<'CAGE_DESKTOP_FILES'\n" + desktopFiles + "\nCAGE_DESKTOP_FILES\nsudo chmod 0755 /usr/local/bin/cage-desktop-files\n" +
		"sudo tee /usr/local/lib/cage-desktop-downloads.py >/dev/null <<'CAGE_DESKTOP_DOWNLOADS'\n" + desktopDownloads + "\nCAGE_DESKTOP_DOWNLOADS\n" +
		"sudo tee /usr/local/bin/cage-save-download >/dev/null <<'CAGE_DESKTOP_DOWNLOAD_COPY'\n" + saveDownload + "\nCAGE_DESKTOP_DOWNLOAD_COPY\nsudo chmod 0755 /usr/local/bin/cage-save-download\n"
}

func imageInputScript() string {
	return nativeInputScript() + fileInputScript() + "\nsudo tee /usr/local/bin/cage-image-input >/dev/null <<'CAGE_IMAGE_INPUT'\n" + imageInput + "\nCAGE_IMAGE_INPUT\nsudo chmod 0755 /usr/local/bin/cage-image-input\n"
}

func phoneBrowserScript() string {
	return "\nsudo tee /usr/local/lib/browser-phone.mjs >/dev/null <<'CAGE_PHONE_BROWSER'\n" + phoneBrowser + "\nCAGE_PHONE_BROWSER\n" +
		"sudo tee /usr/local/lib/browser-phone-network.mjs >/dev/null <<'CAGE_PHONE_NETWORK'\n" + phoneBrowserNetwork + "\nCAGE_PHONE_NETWORK\n"
}

func browserServices() string {
	return deviceObservationScript() + "sudo tee /usr/local/lib/cage-wait-services.py >/dev/null <<'CAGE_WAIT_SERVICES'\n" + guestWaitServices + "\nCAGE_WAIT_SERVICES\n" + toolInstallFunctions() + "\n" + tailnetClientScript() + "sudo tee /usr/local/lib/browser-visibility.mjs >/dev/null <<'CAGE_BROWSER_VISIBILITY'\n" + browserVisibility + "\nCAGE_BROWSER_VISIBILITY\nsudo tee /usr/local/lib/browser-wheel.mjs >/dev/null <<'CAGE_BROWSER_WHEEL'\n" + browserWheel + "\nCAGE_BROWSER_WHEEL\nsudo tee /usr/local/lib/display-density.mjs >/dev/null <<'CAGE_DISPLAY_DENSITY'\n" + displayDensity + "\nCAGE_DISPLAY_DENSITY\n" + displayGovernorScript() + PhoneDesktopProvisionScript() + phoneBrowserScript() + "\nsudo tee /usr/local/lib/browser-extensions.mjs >/dev/null <<'CAGE_BROWSER_EXTENSIONS'\n" + browserExtensions + "\nCAGE_BROWSER_EXTENSIONS\n" + "\nsudo tee /usr/local/lib/browser-extension-archive.py >/dev/null <<'CAGE_EXTENSION_ARCHIVE'\n" + browserExtensionArchive + "\nCAGE_EXTENSION_ARCHIVE\n" + "\nsudo tee /usr/local/lib/browser-private.mjs >/dev/null <<'CAGE_BROWSER_PRIVATE'\n" + browserPrivate + "\nCAGE_BROWSER_PRIVATE\n" + "\nsudo tee /usr/local/lib/browser-cookies.mjs >/dev/null <<'CAGE_BROWSER_COOKIES'\n" + browserCookies + "\nCAGE_BROWSER_COOKIES\n" + "\nsudo tee /usr/local/lib/browser-data.mjs >/dev/null <<'CAGE_BROWSER_DATA'\n" + browserData + "\nCAGE_BROWSER_DATA\n" + "\nsudo tee /usr/local/lib/browser-data-profile.mjs >/dev/null <<'CAGE_BROWSER_DATA_PROFILE'\n" + browserDataProfile + "\nCAGE_BROWSER_DATA_PROFILE\n" + "\nsudo tee /usr/local/lib/browser-data-storage.mjs >/dev/null <<'CAGE_BROWSER_DATA_STORAGE'\n" + browserDataStorage + "\nCAGE_BROWSER_DATA_STORAGE\n" + "\nsudo tee /usr/local/lib/browser-vault.mjs >/dev/null <<'CAGE_BROWSER_VAULT'\n" + browserVault + "\nCAGE_BROWSER_VAULT\n" + guestMemoryScript() + "\n" + guestDiagnostics() + guestAudio + "\n" + guestOpenScript() + splitExtensionScript() + browserClipboardScript() + imageInputScript() + "\nsudo tee /usr/local/lib/browser-uploads.mjs >/dev/null <<'CAGE_BROWSER_UPLOADS'\n" + browserUploads + "\nCAGE_BROWSER_UPLOADS\n" + guestServices + "\nsudo tee /usr/local/lib/browser-downloads.mjs >/dev/null <<'CAGE_BROWSER_DOWNLOADS'\n" + browserDownloads + "\nCAGE_BROWSER_DOWNLOADS\n" + "\nsudo tee /usr/local/bin/cage-editor-migrate >/dev/null <<'CAGE_EDITOR_MIGRATE'\n" + editorMigrate + "\nCAGE_EDITOR_MIGRATE\nsudo chmod 0755 /usr/local/bin/cage-editor-migrate\n" + "\nsudo tee /usr/local/lib/browser-audit.mjs >/dev/null <<'CAGE_BROWSER_AUDIT'\n" + browserAudit + "\nCAGE_BROWSER_AUDIT\n" + "\nsudo tee /usr/local/lib/cage-browser-agent.mjs >/dev/null <<'CAGE_BROWSER_AGENT'\n" + browserAgent + "\nCAGE_BROWSER_AGENT\n" + "sudo tee /usr/local/bin/cage-save-download >/dev/null <<'CAGE_DOWNLOAD_HELPER'\n" + saveDownload + "\nCAGE_DOWNLOAD_HELPER\nsudo chmod 0755 /usr/local/bin/cage-save-download\nprintf 'cage-browser ALL=(root) NOPASSWD: /usr/local/bin/cage-save-download *\\n' | sudo tee /etc/sudoers.d/cage-download >/dev/null\nsudo chmod 0440 /etc/sudoers.d/cage-download\n" + "\nsudo python3 - \"$cage_novnc_root\" <<'CAGE_NOVNC_PATCH'\n" + novncPatch + "\nCAGE_NOVNC_PATCH\n" + "\nsudo tee \"$cage_novnc_root/cage-clipboard.js\" >/dev/null <<'CAGE_CLIPBOARD_JS'\n" + clipboardJS + "\nCAGE_CLIPBOARD_JS\n" + `sudo python3 - <<'PYCODE'
from pathlib import Path
import re
p = Path("/usr/share/novnc/vnc.html")
s = p.read_text()
tag = '<script type="module" src="cage-clipboard.js?cage=8"></script>'
pattern = r'<script type="module" src="cage-clipboard\.js(?:\?cage=\d+)?"></script>'
if re.search(pattern, s):
    s = re.sub(pattern, lambda _: tag, s)
else:
    s = s.replace("</body>", tag + "\n</body>")
p.write_text(s)
PYCODE
`
}

var GuestSetup = APTBootstrapScript + "\n" + guestDependencies + "\n" + browserServices()

//go:embed editor-theme.json
var editorTheme string

//go:embed guest-start.sh
var guestStart string

//go:embed guest-env.sh
var guestEnv string

//go:embed tool-versions.env
var toolVersions string

//go:embed tool-download.py
var toolDownload string

//go:embed guest-tools.sh
var guestTools string

//go:embed debian-mirrors.sh
var DebianMirrorsScript string

//go:embed apt-bootstrap.sh
var aptBootstrap string

// APTBootstrapScript preserves the temporary maintenance proxy through sudo.
var APTBootstrapScript = "set -e\nsudo env APT_CONFIG=\"${CAGE_APT_CONFIG:-/dev/null}\" sh -se <<'CAGE_APT_BOOTSTRAP'\n" + aptBootstrap + "\nCAGE_APT_BOOTSTRAP\n"

// DebianPrepareScript runs before Lima's own dependency installation as well
// as Cage setup. Its version check also covers previously created guests.
var DebianPrepareScript = "#!/bin/sh\n" + APTBootstrapScript + "\n" + DebianMirrorsScript

//go:embed chromium-download.py
var chromiumDownload string

func toolInstallFunctions() string {
	return toolVersions + `
cage_curl_download() {
  python3 - "$@" <<'CAGE_DOWNLOAD_IDLE'
` + toolDownload + `
CAGE_DOWNLOAD_IDLE
}
` + guestTools + "\n" + ubuntuBrowser
}

func ToolInstallPrelude() string {
	return toolInstallFunctions() + `
cage_cache_chromium() {
  local status=0
  sudo env APT_CONFIG="${CAGE_APT_CONFIG:-}" CAGE_SETUP_PROGRESS="${CAGE_SETUP_PROGRESS:-}" /usr/bin/python3 -I - "$@" <<'CAGE_CHROMIUM_DOWNLOAD' || status=$?
` + chromiumDownload + `
CAGE_CHROMIUM_DOWNLOAD
  if (( status >= 128 )); then return "$status"; fi
  if (( status != 0 )); then echo 'Chromium mirror prefetch unavailable; continuing with APT.' >&2; fi
}
`
}

func RequiredToolVersions() map[string]string {
	result := map[string]string{"chromium": "Debian security repository / Ubuntu Chromium latest/stable"}
	for _, line := range strings.Split(toolVersions, "\n") {
		key, value, ok := strings.Cut(line, "=")
		if !ok {
			continue
		}
		switch key {
		case "CAGE_CODE_SERVER_VERSION":
			result["code_server"] = value
		case "CAGE_MISE_VERSION":
			result["mise"] = value
		case "CAGE_GH_VERSION":
			result["gh"] = value
		}
	}
	result["claude"] = "官方最新版（下载时解析）"
	return result
}

func ToolsUpdateScript() string {
	return "set -euo pipefail\nexport PATH=\"$HOME/.local/bin:$PATH\"\n" + `
sudo env DEBIAN_FRONTEND=noninteractive dpkg --configure -a </dev/null
` + APTBootstrapScript + ToolInstallPrelude() + `
sudo env DEBIAN_FRONTEND=noninteractive APT_CONFIG="${CAGE_APT_CONFIG:-/dev/null}" apt-get update </dev/null
cage_install_chromium
sudo env DEBIAN_FRONTEND=noninteractive APT_CONFIG="${CAGE_APT_CONFIG:-/dev/null}" apt-get install -y --no-install-recommends python3-xlib </dev/null || echo 'python3-xlib is unavailable; displays keep their full refresh rate.' >&2
sudo env DEBIAN_FRONTEND=noninteractive APT_CONFIG="${CAGE_APT_CONFIG:-/dev/null}" apt-get install -y --no-install-recommends xsettingsd </dev/null || echo 'xsettingsd is unavailable; displays keep their configured density.' >&2
cage_install_tool mise
cage_install_tool gh
cage_install_tool code-server
cage_install_tool claude
printf 'Cage tool packages are ready; applying browser and editor components.\n'
`
}

func (c Config) EnvironmentScript() string {
	return fmt.Sprintf("export CAGE_TZ=%s\nexport CAGE_LOCALE=%s\nexport CAGE_LANGUAGE=%s\n", shellescape.Quote(c.Timezone), shellescape.Quote(c.Locale), shellescape.Quote(c.BrowserLanguage)) + guestEnv
}

func (c Config) StartScript() string {
	body := c.EnvironmentScript() + "\n" + componentStartScript() + "\n" + guestUpgradeCatalogScript()
	return c.GuestProfile.Linux(markGuestStart(body))
}

func (c Config) SetupScript() string { return c.GuestProfile.Linux(GuestSetup) }

func componentStartScript() string {
	return APTBootstrapScript + "\n" + claudeAccountScript() + codexAccountScript() + dshSSHScript() + browserServices() + "\nsudo tee /etc/claude-cage/editor-theme.json >/dev/null <<'CAGE_EDITOR_THEME'\n" + editorTheme + "\nCAGE_EDITOR_THEME\nif systemctl is-active --quiet cage-editor.service; then sudo systemctl stop cage-editor.service; fi\n" + guestStart
}

func markGuestStart(body string) string {
	manifest, _ := json.Marshal(RequiredGuestManifest())
	return "set -euo pipefail\nsudo rm -f /etc/claude-cage/components.json\n(\n" + body + "\n)\nsudo python3 - <<'CAGE_COMPONENT_MANIFEST'\nfrom pathlib import Path\nimport os,tempfile\np=Path('/etc/claude-cage/components.json')\nfd,name=tempfile.mkstemp(prefix='.components-',dir=p.parent)\nwith os.fdopen(fd,'w') as f:\n f.write(" + fmt.Sprintf("%q", string(manifest)) + ")\n f.flush();os.fsync(f.fileno())\nos.chmod(name,0o644)\nos.replace(name,p)\nCAGE_COMPONENT_MANIFEST\n"
}

type GuestManifest struct {
	Protocol   int    `json:"protocol"`
	Revision   string `json:"revision"`
	AppVersion string `json:"app_version"`
}

var guestRevision = sync.OnceValue(func() string {
	payload := strings.Join([]string{"cage-guest-protocol-1", "discussion-claude-launch-options", guestDependencies, guestEnv, componentStartScript(), ToolInstallPrelude()}, "\x00")
	return fmt.Sprintf("%x", sha256.Sum256([]byte(payload)))
})

func RequiredGuestManifest() GuestManifest {
	return GuestManifest{Protocol: 1, Revision: guestRevision(), AppVersion: version.Version}
}

func (m GuestManifest) Current() bool {
	required := RequiredGuestManifest()
	return m.Protocol == required.Protocol && m.Revision == required.Revision
}

func guestDiagnostics() string {
	return "sudo tee /usr/local/bin/cage-log-run >/dev/null <<'CAGE_LOG_RUN'\n" + diagnostics.GuestRunner() + "\nCAGE_LOG_RUN\nsudo chmod 0755 /usr/local/bin/cage-log-run\n" + `sudo install -d -m 0755 /etc/systemd/journald@cage.conf.d
sudo tee /etc/systemd/journald@cage.conf.d/limits.conf >/dev/null <<'CAGE_JOURNAL'
[Journal]
Storage=persistent
SystemMaxUse=10M
SystemMaxFileSize=1M
RuntimeMaxUse=10M
RuntimeMaxFileSize=1M
MaxRetentionSec=14day
MaxFileSec=1day
RateLimitIntervalSec=30s
RateLimitBurst=200
CAGE_JOURNAL
sudo systemctl try-restart systemd-journald@cage.service
`
}
