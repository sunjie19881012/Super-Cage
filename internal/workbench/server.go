package workbench

import (
	"context"
	"crypto/rand"
	"crypto/subtle"
	"embed"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"github.com/sylvinus/agent-vm/internal/cage"
	"github.com/sylvinus/agent-vm/internal/controlclient"
	"github.com/sylvinus/agent-vm/internal/diagnostics"
	"github.com/sylvinus/agent-vm/internal/guestos"
	"github.com/sylvinus/agent-vm/internal/guestprofile"
	"github.com/sylvinus/agent-vm/internal/host"
	"github.com/sylvinus/agent-vm/internal/hostimage"
	"github.com/sylvinus/agent-vm/internal/keepawake"
	"io"
	"io/fs"
	"log"
	"net/http"
	"net/url"
	"os"
	"os/signal"
	"path/filepath"
	"runtime/debug"
	"strings"
	"sync"
	"sync/atomic"
	"syscall"
	"time"
)

//go:embed web/*
var assets embed.FS

const cookieName = controlclient.CookieName

type controlFile = controlclient.ControlFile
type Server struct {
	desktopViews                                     displayViewDemand
	desktopDisplayUpdate                             func(bool) error
	browserViews                                     displayViewDemand
	browserClears                                    browserClearTracker
	desktopStatus                                    desktopStatusCache
	scienceLast                                      claudeScienceLast
	scienceHost                                      scienceHost
	agentNativeQueue                                 agentNativeQueue
	bridge                                           bridgeAccessState
	conversationFollow                               atomic.Bool  // followConversationID runs
	conversationFollowAt                             atomic.Int64 // when it last started (unix ns)
	macSetupProjectsChecked                          time.Time
	macSetupProjectsAttempt                          time.Time
	macSetupSharingConfirmed                         bool
	macSetupSharingAttempt                           time.Time
	macSetupSharingStatus                            macOSScreenSharingStatus
	macProjectsRetryAt                               time.Time
	macLoginLease                                    *macLoginLease
	macosGuest                                       *guestos.MacOSProfile
	screenSharing                                    macOSScreenSharing
	macResources                                     macOSResourceObserver
	windowsGuest                                     *guestos.WindowsProfile
	windowsState                                     windowsGuestState
	windowsProjectHistory                            map[string]string
	clipboardFiles                                   map[string]clipboardFileSelection
	clipboardRelease                                 func([]string)
	clipboardCancel                                  context.CancelFunc
	clipboardGuestSession                            string
	phones                                           mobilePairing
	devices                                          deviceLinks
	keepAwake                                        func(context.Context, func(keepawake.State)) // nil: keepawake.Run
	instanceID                                       string
	clientOnly                                       bool
	desktopEntry                                     bool
	appUpdateConfigPath                              string
	windowOwners                                     map[int]bool
	remote                                           *remoteGateway
	account                                          *localAccount
	identity                                         ControllerIdentity
	guestManifest                                    *cage.GuestManifest
	clients                                          clientPresence // last good presence reading (client_presence.go)
	clientsTracked                                   bool           // set for a Linux-guest workload, the only one that reads presence
	agentState                                       agentState     // 其他客户端 jobs and verify reads (agents.go)
	guestUpdateRequired                              bool
	macComponentsChecked                             bool
	guestUpdateError                                 string
	storageRecoveryError                             string
	closing                                          bool
	shutdown                                         func()
	claudeAccounts                                   claudeAccountManager
	codexAccounts                                    codexAccountManager
	agentCLIs                                        agentManager
	t3code                                           t3CodeManager
	magpie                                           magpieManager
	herdr                                            herdrManager
	orca                                             orcaManager
	externalSessions                                 externalSessionManager
	favoritesMu                                      sync.Mutex
	diagnosticMu                                     sync.Mutex
	localTerminal                                    localTerminalGate // opening windows in the owner's terminal app
	diagnosticRateMu                                 sync.Mutex
	diagnosticWindow                                 time.Time
	diagnosticCount                                  int
	tickets                                          map[string]time.Time
	browserControl                                   *browserClient
	controlSession                                   guestSession
	guestScripts                                     guestScriptCache
	nativeControl                                    nativeControl
	nativeBrowserUsed                                atomic.Int64
	windowsBrowserControl                            *windowsBrowserClient
	nativeDownloads                                  map[string]*nativeDownload
	nativeDownloadSlots                              chan struct{}
	nativeDownloadRevision                           uint64
	windowsNetwork                                   *windowsHostNetwork
	appUpdate                                        appUpdateState
	appUpdateSealed                                  bool
	op                                               sync.Mutex
	profile, configPath, exe, origin, token, session string
	proofKey                                         string
	mu                                               sync.Mutex
	preferences                                      Preferences
	jobs                                             jobManager
	ready                                            bool
	location                                         *Location
	exitProbeError                                   string
	locationError                                    string
	networkIntentError                               string
	credentials                                      guestCredentials
	terminals                                        terminalManager
	mobileCLI                                        mobileCLIStore
	conversationMu                                   sync.Mutex
	cliDiscovery                                     cliDiscovery
	mobileConnectMu                                  sync.Mutex
	mobileUploads                                    mobileUploads
	audioClients                                     int
	projectShares                                    map[string]*projectShare
	projectErrors                                    []projectShareError
	clientMounts                                     map[string]*guestClientMount
	clientWorkspace                                  string
	safety                                           safetyState
	recovery                                         networkRecovery
	locations                                        map[string]Location
	monitorCancel                                    context.CancelFunc
	monitorWake                                      chan struct{}
	monitorLastResult                                map[string]string
	monitorLastLogged                                map[string]time.Time
	networkMonitorDone                               chan struct{}
	projectOperationWaiters                          int
	monitorSafetyOp                                  sync.Mutex
	safetyOp                                         sync.Mutex
	networkPaused                                    bool
	proxyNetworkLost                                 bool
	proxyRefreshAttempted                            map[string]time.Time
	runtimeRestore                                   workbenchRuntimeRestore
	checkCancel                                      context.CancelFunc
	lifeContext                                      context.Context
	lifeCancel                                       context.CancelFunc
	monitors                                         sync.WaitGroup
	activities                                       sync.WaitGroup
	closeOnce                                        sync.Once
	closeErr                                         error
	controlPublished                                 bool
	entry                                            entryService
}

func randomToken() string {
	b := make([]byte, 32)
	if _, err := rand.Read(b); err != nil {
		panic(err)
	}
	return hex.EncodeToString(b)
}
func equalSecret(a, b string) bool {
	return len(a) > 0 && subtle.ConstantTimeCompare([]byte(a), []byte(b)) == 1
}
func Serve(configPath string) error { return serve(configPath, false, "") }

func ServeClient(configPath string) error { return serve(configPath, true, "") }

// ServeDesktop is the desktop window's connection gateway. Its control lock and
// logs live separately from the workload it may later attach to.
func ServeDesktop(fullConfigPath string) error {
	return serve(desktopConfigPath(fullConfigPath), false, fullConfigPath)
}

func serve(configPath string, clientOnly bool, fullConfigPath string) (returned error) {
	store := diagnostics.New(filepath.Dir(configPath))
	diagnostics.SetDefault(store)
	if err := store.Clean(); err != nil {
		return err
	}

	diagnostics.Log("info", "controller", "service starting")
	defer func() { diagnostics.Log("info", "controller", "service stopped") }()
	profile := filepath.Dir(configPath)
	if err := host.EnsurePrivateDir(profile); err != nil {
		return err
	}
	lock, err := openControllerLock(profile, os.O_CREATE|os.O_RDWR)
	if err != nil {
		return err
	}
	defer lock.Close()
	if err = lockControllerForStart(lock); err != nil {
		if controllerLockContended(err) {
			return errors.New("此配置已有工作台服务正在运行")
		}
		return fmt.Errorf("无法锁定工作台控制文件: %w", err)
	}
	if err := host.ProtectFile(lock.Name()); err != nil {
		return err
	}
	if err := store.ImportLegacy(filepath.Dir(configPath)); err != nil {
		diagnostics.Log("warn", "diagnostics", "legacy log import failed: "+err.Error())
	}
	exe, err := os.Executable()
	if err != nil {
		return err
	}
	listener, port, err := listenController(profile)
	if err != nil {
		diagnostics.Log("error", "controller", err.Error())
		return err
	}
	defer listener.Close()
	s := &Server{profile: profile, configPath: configPath, exe: exe, clientOnly: clientOnly, origin: fmt.Sprintf("http://localhost:%d", port), token: randomToken(), session: randomToken(), preferences: Preferences{Keyboard: defaultKeyboard(), AutoTimezone: true, AutoLanguage: true, BalancedDisplay: true, ProjectFileCache: true}}
	s.proofKey = randomToken()
	s.desktopEntry = fullConfigPath != ""
	s.appUpdateConfigPath = configPath
	if fullConfigPath != "" {
		s.appUpdateConfigPath = fullConfigPath
	}
	workload := !s.desktopEntry && !clientOnly
	if s.desktopEntry {
		if err = importDesktopConnections(filepath.Dir(fullConfigPath), profile); err != nil {
			return err
		}
		s.remote = newDesktopGateway(profile, NewDesktopLocalController(fullConfigPath, exe))
		s.remote.desktop.localVMs = newLocalVMStore(filepath.Dir(fullConfigPath), exe)
		go s.pruneLocalTerminal()
	} else {
		s.remote = newRemoteGateway(profile)
		s.remote.clientOnly = clientOnly
	}
	defer s.remote.close()
	defer s.devices.shutdown()
	if workload {
		if err = guestos.RecoverWindowsStorage(context.Background(), profile); err != nil {
			s.failStorageRecovery(err)
		}
		s.macosGuest, err = guestos.LoadMacOSProfile(profile)
		if err != nil {
			return err
		}
		s.windowsGuest, err = guestos.LoadWindowsProfile(profile)
		if err != nil {
			return err
		}
		if s.macosGuest != nil && s.windowsGuest != nil {
			return errors.New("一个配置只能绑定一个客机系统")
		}
		if s.windowsGuest != nil {
			pending, err := guestos.WindowsCloneCleanupPending(profile)
			if err != nil {
				return err
			}
			if pending {
				s.windowsGuest = nil
			}
		}
		s.instanceID, err = ensureRemoteInstance(profile)
		if err != nil {
			return err
		}
		s.account, err = loadLocalAccount(profile)
		if err != nil {
			return err
		}
		defer s.account.lock()
		defer func() { returned = errors.Join(returned, s.closeService()) }()
		if b, e := os.ReadFile(filepath.Join(profile, "workbench.json")); e == nil {
			// Existing profiles without this field used manual language settings.
			s.preferences.AutoLanguage = false
			// Preserve the original density of profiles saved before this setting.
			s.preferences.BalancedDisplay = false
			_ = json.Unmarshal(b, &s.preferences)
		}
		if s.macosGuest == nil && s.windowsGuest == nil {
			s.clientsTracked = true
			s.clients = loadClientPresence(profile)
		}
		if !s.storageRecoveryStatus().Required {
			if err = s.prepareEnvironment(); err != nil {
				if s.windowsGuest == nil {
					return err
				}
				s.failStorageRecovery(err)
			}
		}
		// Invalid intent keeps the gate paused and its error visible in status.
		s.restoreNetworkIntent()
		if s.preferences.Keyboard == "" {
			s.preferences.Keyboard = defaultKeyboard()
		}
		if _, e := os.Stat(configPath); os.IsNotExist(e) {
			if err = writePrivate(configPath, defaultConfig()); err != nil {
				return err
			}
		}
		// A previously running VM cannot keep an unmanaged endpoint online.
		if s.macosGuest != nil {
			_ = s.closeProxyGate("控制服务已重新连接，外网等待重新检查")
		} else if cfg, e := loadConfig(configPath); s.windowsGuest == nil && (e != nil || cfg.RequireManagedProxy(profile) != nil) {
			_ = s.closeProxyGate("尚未配置有效节点，外网保持关闭")
		}
		if s.networkPaused && s.windowsGuest == nil {
			_ = s.closeProxyGate("网络保持暂停，请手动恢复后再联网")
		}
		s.startMonitors()
		if err := s.restoreDevices(); err != nil {
			diagnostics.Log("warn", "devices", "paired devices not fully restored: "+err.Error())
		}
		defer s.stopDevices()
	}
	s.identity, err = currentController()
	if err != nil {
		return err
	}
	if err = writePrivate(filepath.Join(profile, "control.json"), s.controlRecord(port)); err != nil {
		return err
	}
	s.controlPublished = true
	if workload && s.bridgeSupported() {
		stopBridge, bridgeErr := s.startBridgeListener()
		if bridgeErr != nil {
			diagnostics.Log("warn", "bridge", "local bridge listener unavailable: "+bridgeErr.Error())
		} else {
			defer stopBridge()
		}
	}
	if !workload {
		defer os.Remove(filepath.Join(profile, "control.json"))
	} else {
		// Off (the default) starts nothing.
		s.syncScienceFront()
		defer s.stopScienceFront()
	}
	serverErrors := store.Stream("http", "error")
	defer serverErrors.Close()
	server := &http.Server{ErrorLog: log.New(serverErrors, "", 0), Handler: s.handler(), ReadHeaderTimeout: 5 * time.Second, IdleTimeout: 60 * time.Second, MaxHeaderBytes: 16 << 10}
	defer server.Close()
	shutdownDone := make(chan struct{})
	var shutdownOnce sync.Once
	s.shutdown = func() {
		shutdownOnce.Do(func() {
			defer close(shutdownDone)
			s.beginClose()
			ctx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
			defer cancel()
			_ = server.Shutdown(ctx)
			_ = server.Close()
		})
	}
	signals, stopSignals := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stopSignals()
	serveDone := make(chan struct{})
	defer close(serveDone)
	if s.desktopEntry {
		go s.watchDesktopOwners(serveDone)
	}
	if workload {
		// Finish update recovery before submitting an optional boot-time
		// container start through the normal workbench job queue.
		go func() {
			s.resumeAppUpdateChain()
			s.autostartContainer()
		}()
	}
	go func() {
		select {
		case <-signals.Done():
			s.shutdown()
		case <-serveDone:
		}
	}()
	err = server.Serve(listener)
	if errors.Is(err, http.ErrServerClosed) {
		<-shutdownDone
		return nil
	}
	return err
}
func (s *Server) handler() http.Handler {
	mux := newDiscoverableMux()
	mux.HandleFunc("GET /api/agent/routes", func(w http.ResponseWriter, r *http.Request) {
		// ?access=1 adds what each route allows an agent and why.
		if r.URL.Query().Get("access") != "" {
			jsonReply(w, agentRoutesWithAccess(mux.routes()))
			return
		}
		jsonReply(w, mux.routes())
	})
	s.agentRoutes(mux)
	mux.HandleFunc("POST /api/agent/bridge/credentials", s.bridgeAdmin)
	mux.HandleFunc("POST /api/agent/bridge/credentials/{id}/bind", s.bridgeAdmin)
	mux.HandleFunc("DELETE /api/agent/bridge/credentials/{id}", s.bridgeAdmin)
	s.agentNativeRoutes(mux)
	s.mobileCLIRoutes(mux)
	s.mobileControlRoutes(mux)
	s.mobileSurfaceRoutes(mux)
	mux.HandleFunc("GET /api/mobile-pair", s.phoneStatus)
	mux.HandleFunc("POST /api/mobile-pair", s.deviceWindowOnly(s.inviteDevice))
	mux.HandleFunc("DELETE /api/mobile-pair", s.removePhone)
	mux.HandleFunc("POST /api/mobile/device", s.reportPhoneDevice)
	s.deviceRoutes(mux)
	mux.HandleFunc("GET /healthz", func(w http.ResponseWriter, r *http.Request) { jsonReply(w, map[string]bool{"ready": true}) })
	mux.HandleFunc("POST /api/launch", func(w http.ResponseWriter, r *http.Request) {
		if !s.launcherAuthenticated(w, r) {
			return
		}
		jsonReply(w, launchResponse{ConfigPath: s.configPath, ClientOnly: s.clientOnly, DesktopGateway: s.desktopEntry, URL: s.origin + "/?launch=" + randomToken()[:8] + "#" + s.issueTicket(), Controller: s.launchIdentity()})
	})
	if s.desktopEntry || s.clientOnly {
		mux.HandleFunc("POST /api/handoff", s.handoffEntry)
	} else {
		mux.HandleFunc("POST /api/handoff", s.handoff)
		mux.HandleFunc("POST /api/desktop-local/trusted-login", s.localTrustedLogin)
		mux.HandleFunc("POST /api/desktop-local/app-update-handoff", s.appUpdateHandoff)
		mux.HandleFunc("POST /api/desktop-local/app-update-blockers", s.appUpdateBlockers)
		mux.HandleFunc("POST /api/desktop-local/{action}", s.desktopLocalControl)
	}
	if s.desktopEntry {
		mux.HandleFunc("POST /api/desktop-owner", s.registerDesktopOwner)
	}
	mux.HandleFunc("POST /api/session", func(w http.ResponseWriter, r *http.Request) {
		var v struct {
			Token string `json:"token"`
		}
		if !readJSON(w, r, &v) {
			return
		}
		if !s.consumeTicket(v.Token) {
			http.Error(w, "访问凭证无效，请从 Super Cage 应用重新打开。", http.StatusUnauthorized)
			return
		}
		http.SetCookie(w, &http.Cookie{Name: s.cookieName(), Value: s.session, Path: "/", HttpOnly: true, SameSite: http.SameSiteStrictMode, MaxAge: 86400 * 30})
		jsonReply(w, map[string]bool{"ok": true})
	})
	mux.HandleFunc("GET /api/status", s.status)
	mux.HandleFunc("GET /api/environment/initialization", s.initialization)
	mux.HandleFunc("POST /api/environment/initialization", s.initialization)
	mux.HandleFunc("GET /api/remote/manifest", s.remoteManifest)
	mux.HandleFunc("GET /api/projects/directories", s.projectDirectories)
	mux.HandleFunc("POST /api/input", s.remoteInput)
	mux.HandleFunc("GET /api/diagnostics", s.diagnosticStatus)
	mux.HandleFunc("POST /api/diagnostics/events", s.diagnosticEvent)
	mux.HandleFunc("GET /api/diagnostics/export", s.diagnosticExport)
	mux.HandleFunc("GET /api/claude-accounts", s.listClaudeAccounts)
	mux.HandleFunc("POST /api/claude-accounts", s.mutateClaudeAccounts)
	mux.HandleFunc("GET /api/codex-accounts", s.listCodexAccounts)
	mux.HandleFunc("POST /api/codex-accounts", s.mutateCodexAccounts)
	mux.HandleFunc("GET /api/agent-clis", s.listAgents)
	mux.HandleFunc("POST /api/agent-clis/install", s.installAgentHTTP)
	mux.HandleFunc("POST /api/agent-clis/{id}/package", s.installAgentPackageHTTP)
	mux.HandleFunc("POST /api/agent-clis/uninstall", s.uninstallAgentHTTP)
	mux.HandleFunc("POST /api/agent-clis/config", s.updateAgentConfigHTTP)
	mux.HandleFunc("POST /api/agent-clis/custom", s.saveCustomAgentHTTP)
	mux.HandleFunc("DELETE /api/agent-clis/custom/{id}", s.deleteCustomAgentHTTP)
	mux.HandleFunc("GET /api/agent-clis/{id}/accounts", s.listAgentAccountsHTTP)
	mux.HandleFunc("POST /api/agent-clis/{id}/accounts", s.mutateAgentAccountsHTTP)
	mux.HandleFunc("POST /api/agent-clis/{id}/models", s.listAgentModelsHTTP)
	mux.HandleFunc("GET /api/t3code", s.t3CodeStatusHTTP)
	mux.HandleFunc("POST /api/t3code/config", s.t3CodeConfigHTTP)
	mux.HandleFunc("POST /api/t3code/install", s.t3CodeInstallHTTP)
	mux.HandleFunc("POST /api/t3code/open", s.t3CodeOpenHTTP)
	mux.HandleFunc("POST /api/t3code/{action}", s.t3CodeActionHTTP)
	mux.HandleFunc("GET /api/magpie", s.magpieStatusHTTP)
	mux.HandleFunc("POST /api/magpie/config", s.magpieConfigHTTP)
	mux.HandleFunc("POST /api/magpie/route", s.magpieRouteHTTP)
	mux.HandleFunc("POST /api/magpie/install", s.magpieInstallHTTP)
	mux.HandleFunc("POST /api/magpie/uninstall", s.magpieUninstallHTTP)
	mux.HandleFunc("POST /api/magpie/open", s.magpieOpenHTTP)
	mux.HandleFunc("POST /api/magpie/{action}", s.magpieActionHTTP)
	mux.HandleFunc("GET /api/herdr", s.herdrStatusHTTP)
	mux.HandleFunc("POST /api/herdr/config", s.herdrConfigHTTP)
	mux.HandleFunc("POST /api/herdr/install", s.herdrInstallHTTP)
	mux.HandleFunc("POST /api/herdr/uninstall", s.herdrUninstallHTTP)
	mux.HandleFunc("GET /api/herdr/legacy", s.herdrLegacyHTTP)
	mux.HandleFunc("POST /api/herdr/legacy/uninstall", s.herdrLegacyUninstallHTTP)
	mux.HandleFunc("POST /api/herdr/{action}", s.herdrActionHTTP)
	mux.HandleFunc("GET /api/orca", s.orcaStatusHTTP)
	mux.HandleFunc("GET "+guestOrcaRestoreRoute, s.guestOrcaRestoreHTTP)
	mux.HandleFunc("POST "+guestOrcaRestoreRoute, s.guestOrcaRestoreHTTP)
	s.registerExternalSessionRoutes(mux)
	mux.HandleFunc("POST /api/orca/config", s.orcaConfigHTTP)
	mux.HandleFunc("POST /api/orca/install", s.orcaInstallHTTP)
	mux.HandleFunc("POST /api/orca/uninstall", s.orcaUninstallHTTP)
	mux.HandleFunc("POST /api/orca/open", s.orcaOpenHTTP)
	mux.HandleFunc("POST /api/orca/pair", s.orcaPairHTTP)
	mux.HandleFunc("POST /api/orca/sync-projects", s.orcaSyncProjectsHTTP)
	mux.HandleFunc("POST /api/orca/{action}", s.orcaActionHTTP)
	mux.HandleFunc("GET /api/vault", s.vaultList)
	mux.HandleFunc("POST /api/vault", s.vaultMutation)
	mux.HandleFunc("POST /api/vault/browser", s.vaultBrowser)
	mux.HandleFunc("GET /api/account", s.accountStatus)
	mux.HandleFunc("POST /api/account/{action}", s.accountAction)
	mux.HandleFunc("GET /api/settings", s.getSettings)
	mux.HandleFunc("GET /api/client/about", s.appAbout)
	mux.HandleFunc("POST /api/client/about", s.appAbout)
	mux.HandleFunc("GET /api/app-update", s.appUpdateStatus)
	mux.HandleFunc("POST /api/app-update/policy", s.appUpdatePolicy)
	mux.HandleFunc("GET /api/app-update/interruptions", s.appUpdateInterruptions)
	mux.HandleFunc("GET /api/app-update/terminals", s.appUpdateTerminals)
	mux.HandleFunc("POST /api/projects/open", s.openProject)
	mux.HandleFunc("POST /api/projects/save", s.saveProject)
	mux.HandleFunc("POST /api/projects/remove", s.removeProject)
	mux.HandleFunc("POST /api/projects/refresh", s.refreshProjectFiles)
	mux.HandleFunc("POST /api/projects/client-share", s.guestClientShare)
	mux.HandleFunc("GET /api/projects/client-share", s.guestClientShare)
	mux.HandleFunc("GET /api/environment/versions", s.environmentVersions)
	mux.HandleFunc("POST /api/environment/device-check", s.deviceCheck)
	mux.HandleFunc("GET /api/environment/guest-profile", s.guestProfileOptions)
	mux.HandleFunc("POST /api/environment/guest-profile/preview", s.guestProfileOptions)
	s.registerCacheMaintenance(mux)
	mux.HandleFunc("GET /api/environment/guest-systems", s.guestInstallation)
	mux.HandleFunc("GET /api/environment/guest-systems/clone", s.hostClone)
	mux.HandleFunc("DELETE /api/environment/guest-systems", s.guestInstallation)
	mux.HandleFunc("POST /api/environment/guest-systems/activate", s.guestInstallation)
	mux.HandleFunc("GET /api/macos/install-recovery", s.macOSInstallRecovery)
	mux.HandleFunc("POST /api/macos/install-recovery", s.macOSInstallRecovery)
	mux.HandleFunc("GET /api/environment/storage", s.environmentStorage)
	mux.HandleFunc("POST /api/environment/storage", s.environmentStorage)
	mux.HandleFunc("POST /api/environment/storage/recover", s.recoverEnvironmentStorage)
	mux.HandleFunc("GET /api/environment/resources", s.resourceStatus)
	mux.HandleFunc("POST /api/environment/resources", s.applyResources)
	mux.HandleFunc("POST /api/environment/update", s.updateEnvironment)
	mux.HandleFunc("POST /api/environment/tools", s.updateEnvironmentTools)
	mux.HandleFunc("POST /api/environment/macos-screen-sharing", s.openMacOSScreenSharing)
	mux.HandleFunc("GET /api/appearance", s.getAppearance)
	mux.HandleFunc("GET /api/favorites", s.serveFavorites)
	mux.HandleFunc("POST /api/favorites", s.serveFavorites)
	mux.HandleFunc("POST /api/appearance", s.saveAppearance)
	mux.HandleFunc("GET /api/appearance/codex", s.codexAppearance)
	mux.HandleFunc("POST /api/settings/probe", s.probe)
	mux.HandleFunc("GET /api/proxy", s.proxyStatus)
	mux.HandleFunc("POST /api/proxy/delay", s.proxyDelay)
	mux.HandleFunc("GET /api/proxy/connections", s.proxyConnections)
	mux.HandleFunc("GET /api/proxy/logs", s.proxyLogs)
	mux.HandleFunc("POST /api/proxy/{action}", s.proxyMutation)
	mux.HandleFunc("POST /api/settings", s.saveSettings)
	mux.HandleFunc("POST /api/restore", s.restore)
	mux.HandleFunc("POST /api/start", s.start)
	mux.HandleFunc("POST /api/stop", s.stop)
	mux.HandleFunc("POST /api/safety/check", s.safetyCheck)
	mux.HandleFunc("POST /api/safety/close", s.pauseNetwork)
	mux.HandleFunc("GET /api/safety/report", s.safetyExport)
	mux.HandleFunc("GET /api/tailscale", s.tailnet)
	mux.HandleFunc("POST /api/tailscale/{action}", s.tailnet)
	mux.HandleFunc("GET /api/browser/tabs", s.browser)
	mux.HandleFunc("GET /api/browser/events", s.browserEvents)
	mux.HandleFunc("POST /api/browser/clipboard", s.browserClipboard)
	mux.HandleFunc("GET /api/browser/preferences", s.browserPreferences)
	mux.HandleFunc("POST /api/browser/preferences", s.browserPreferences)
	mux.HandleFunc("POST /api/browser/extensions/upload", s.browserExtensionUpload)
	mux.HandleFunc("POST /api/browser/data", s.browserData)
	mux.HandleFunc("GET /api/browser/data-settings", s.browserDataSettingsRoute)
	mux.HandleFunc("POST /api/browser/data-settings", s.browserDataSettingsRoute)
	mux.HandleFunc("GET /api/client/browser-extensions", s.localBrowserExtensions)
	mux.HandleFunc("POST /api/client/browser-extensions", s.localBrowserExtensions)
	mux.HandleFunc("POST /api/browser/{action}", s.browser)
	mux.HandleFunc("POST /api/input/image", s.imageInput)
	mux.HandleFunc("POST /api/input/text", s.textInput)
	mux.HandleFunc("POST /api/input/paste/start", s.pasteInputStart)
	mux.HandleFunc("POST /api/input/paste/cancel", s.pasteInputCancel)
	mux.HandleFunc("POST /api/input/files/{action}", s.fileInputAction)
	mux.HandleFunc("POST /api/input/files/{target}/{id}", s.fileInputUpload)
	mux.HandleFunc("GET /api/input/files/desktop/requests", s.desktopFileRequests)
	mux.HandleFunc("POST /api/input/files/desktop/open", s.desktopFileOpenAction)
	mux.HandleFunc("POST /api/browser/files/uploads/{id}", s.browserUpload)
	mux.HandleFunc("GET /api/browser/files/downloads/{id}", s.browserDownload)
	mux.HandleFunc("GET /api/browser/files/downloads/{id}/{action}", s.browserDownload)
	mux.HandleFunc("GET /api/browser/files/saved", s.savedBrowserDownloads)
	mux.HandleFunc("GET /api/vnc-credentials", func(w http.ResponseWriter, r *http.Request) {
		s.mu.Lock()
		defer s.mu.Unlock()
		if !s.ready {
			http.Error(w, "环境尚未就绪", 409)
			return
		}
		// A Windows guest's browser takes the viewer's density with each size;
		// one that predates it answers without a density and keeps its own.
		// A Linux guest scrolls its page by the viewer's distance, outside the
		// display stream. The native guests negotiate it inside theirs.
		jsonReply(w, map[string]any{"password": s.credentials.VNCPassword, "display_scale": s.credentials.DisplayScale, "dynamic_scale": s.credentials.DynamicScale || s.windowsGuest != nil, "pixel_wheel": s.macosGuest == nil && s.windowsGuest == nil})
	})
	mux.HandleFunc("GET /api/vnc", s.vnc)
	mux.HandleFunc("GET /api/manual-browser", s.manualBrowserStatus)
	mux.HandleFunc("POST /api/manual-browser/{action}", s.manualBrowserAction)
	mux.HandleFunc("GET /api/manual-browser/vnc-credentials", s.manualBrowserCredentials)
	mux.HandleFunc("GET /api/manual-browser/vnc", s.manualBrowserVNC)
	mux.HandleFunc("GET /api/claude-desktop", s.claudeDesktopStatus)
	mux.HandleFunc("GET /api/claude-desktop/vnc-credentials", s.claudeDesktopCredentials)
	mux.HandleFunc("GET /api/claude-desktop/vnc", s.claudeDesktopVNC)
	mux.HandleFunc("POST /api/claude-desktop/resize", s.claudeDesktopResize)
	mux.HandleFunc("POST /api/claude-desktop/{action}", s.claudeDesktopAction)
	mux.HandleFunc("GET /api/agents", s.agentsList)
	mux.HandleFunc("POST /api/agents/cancel", agentsWindowOnly(s.agentsCancel))
	mux.HandleFunc("POST /api/agents/{id}/{action}", agentsWindowOnly(s.agentsAction))
	mux.HandleFunc("GET /api/claude-science", s.claudeScienceStatus)
	mux.HandleFunc("POST /api/claude-science/{action}", s.claudeScienceAction)
	mux.HandleFunc("GET /api/claude-science/host-render", s.scienceHostRenderRead)
	if s.macosGuest != nil {
		mux.HandleFunc("POST /api/macos/first-setup", s.macOSLoginWindow)
		mux.HandleFunc("POST /api/macos/login", s.macOSLoginWindow)
		mux.HandleFunc("POST /api/macos/maintenance", s.macOSLoginWindow)
		s.registerMacOSClaudeRoutes(mux)
		s.registerMacOSBrowserRoutes(mux)
		mux.HandleFunc("POST /api/macos/project-approval", s.macOSProjectApproval)
		mux.HandleFunc("POST /api/macos/exit-policy", s.bindMacOSExit)
	}
	mux.HandleFunc("GET /api/terminals", s.listTerminals)
	mux.HandleFunc("GET /api/terminals/viewers", s.terminalViewers)
	mux.HandleFunc("GET /api/audio", s.audio)
	mux.HandleFunc("GET /api/clipboard", s.sharedClipboard)
	mux.HandleFunc("POST /api/clipboard/copy", s.clipboardCopy)
	mux.HandleFunc("POST /api/clipboard/files", s.clipboardArchive)
	mux.HandleFunc("GET /api/clipboard/files/{id}", s.clipboardArchive)
	mux.HandleFunc("DELETE /api/clipboard/files/{id}", s.clipboardArchive)
	mux.HandleFunc("POST /api/terminals", s.newTerminal)
	mux.HandleFunc("DELETE /api/terminals/{id}", s.closeTerminal)
	mux.HandleFunc("POST /api/terminals/{id}/login-link", s.terminalLoginLink)
	mux.HandleFunc("POST /api/terminals/{id}/metadata", s.terminalSessionMetadata)
	mux.HandleFunc("GET /api/terminals/{id}/stream", s.terminalStream)
	s.entryRoutes(mux)
	web, _ := fs.Sub(assets, "web")
	mux.Handle("GET /", newEntryStaticHandler(web, s.phoneEntry, s.phoneEntryAvailable))
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		origin, err := url.Parse(s.origin)
		if err != nil || r.Host != origin.Host {
			http.Error(w, "Host refused", 403)
			return
		}
		w.Header().Set("Cache-Control", "no-store")
		w.Header().Set("X-Content-Type-Options", "nosniff")
		w.Header().Set("Referrer-Policy", "no-referrer")
		w.Header().Set("X-Frame-Options", "DENY")
		frames, checks := s.scienceDocumentSources(r)
		w.Header().Set("Content-Security-Policy", "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; connect-src 'self' ws://"+origin.Host+checks+"; img-src 'self' data: blob:; media-src 'self' blob:; font-src 'self'; object-src 'none'; frame-src "+frames+"; base-uri 'none'; form-action 'self'; frame-ancestors 'none'")
		if (r.Method != "GET" && r.Method != "HEAD") || strings.EqualFold(r.Header.Get("Upgrade"), "websocket") {
			if r.Header.Get("Origin") != s.origin {
				http.Error(w, "Origin refused", 403)
				return
			}
		}
		// The identity proof answers before any credential is sent, on this
		// listener only, in every mode (control_proof.go).
		if r.URL.Path == controllerProofPath {
			s.controllerProof(w, r)
			return
		}
		// Launcher-token routes are handled only by this listener, never by a
		// selected workload. They perform their own authentication.
		if strings.HasPrefix(r.URL.Path, "/api/desktop-local/") || r.URL.Path == "/api/desktop-owner" {
			if (strings.HasPrefix(r.URL.Path, "/api/desktop-local/") && (s.desktopEntry || s.clientOnly)) || (r.URL.Path == "/api/desktop-owner" && !s.desktopEntry) {
				http.NotFound(w, r)
				return
			}
			mux.ServeHTTP(w, r)
			return
		}
		if r.URL.Path == "/api/remote/manifest" && (s.desktopEntry || s.clientOnly) {
			http.NotFound(w, r)
			return
		}
		if strings.HasPrefix(r.URL.Path, "/api/") && r.URL.Path != "/api/session" && r.URL.Path != "/api/launch" && r.URL.Path != "/api/handoff" {
			c, e := r.Cookie(s.cookieName())
			if e != nil || !equalSecret(c.Value, s.session) {
				http.Error(w, "请从 Super Cage 应用重新打开工作台", 401)
				return
			}
		}
		// App metadata belongs to this executable, even while an SSH workload
		// is selected. Like client/context, it uses local session authentication.
		if r.URL.Path == "/api/client/about" {
			mux.ServeHTTP(w, r)
			return
		}
		if s.macosGuest == nil && !s.desktopEntry && !s.clientOnly && strings.HasPrefix(r.URL.Path, "/api/") {
			pending, err := guestos.LoadInstallation(s.profile)
			if err != nil {
				if !macOSInstallRecoveryRoute(r.Method, r.URL.Path) {
					http.Error(w, "安装记录无法读取，请保留现有数据", http.StatusConflict)
					return
				}
			}
			if pending != nil && pending.System == guestos.MacOS && !macOSInstallRecoveryRoute(r.Method, r.URL.Path) {
				http.Error(w, "macOS 客机尚未完成安装", http.StatusConflict)
				return
			}
		}
		if strings.HasPrefix(r.URL.Path, "/api/agent/native") || r.URL.Path == "/api/agent/routes" {
			mux.ServeHTTP(w, r)
			return
		}
		// A window's requests to a joined computer (device_links.go).
		if s.routeDevice(w, r) {
			return
		}
		if s.windowsGuest != nil && (!windowsWorkbenchRoute(r.URL.Path) || s.windowsGuest.Remote() && strings.HasPrefix(r.URL.Path, "/api/projects/")) {
			s.windowsUnavailable(w)
			return
		}
		if s.macosGuest != nil && (!macOSWorkbenchRoute(r.URL.Path) || s.macSetupPending() && !macOSSetupRoute(r.URL.Path)) {
			http.Error(w, "此功能尚未接入 macOS 客机", http.StatusConflict)
			return
		}
		if s.scienceEntryRefuses(w, r) {
			return
		}
		if strings.HasPrefix(r.URL.Path, "/api/mobile/") {
			// Device trust is scoped to this host. Never forward a paired phone
			// into a different host selected by the desktop SSH client.
			if s.desktopEntry && !s.clientOnly && s.remote != nil && s.remote.desktop != nil && r.Header.Get(connectionHeader) != "" {
				// The desktop's own viewer pins the selected local workload's
				// connection generation. routeRemote checks the acquired target.
				if s.routeRemote(w, r) {
					return
				}
			}
			if s.clientOnly || s.desktopEntry {
				http.Error(w, "请连接运行 Super Cage 环境的主机", http.StatusConflict)
				return
			}
		} else if s.macosGuest == nil && s.windowsGuest == nil && s.routeRemote(w, r) {
			return
		}
		ctx, finish, err := s.beginActivity(r.Context())
		if err != nil {
			http.Error(w, "后台正在更新，请重新打开 Super Cage。", http.StatusServiceUnavailable)
			return
		}
		defer finish()
		r = r.WithContext(ctx)
		accountRoute := r.URL.Path == "/api/account" || strings.HasPrefix(r.URL.Path, "/api/account/")
		bootstrapRoute := r.URL.Path == "/api/session" || r.URL.Path == "/api/launch" || r.URL.Path == "/api/handoff" || r.URL.Path == "/api/remote/manifest"
		trustedDesktop := s.hasTrustedView(r)
		_, phoneRoom := s.pairedDevice(r)
		if phoneRoom != nil {
			s.notePhoneRequest()
		} else if !trustedDesktop && !bootstrapRoute && strings.HasPrefix(r.URL.Path, "/api/") {
			s.noteRemoteRequest()
		}
		if (s.windowsGuest != nil || s.macosGuest != nil) && strings.HasPrefix(r.URL.Path, "/api/") && !bootstrapRoute && !trustedDesktop && phoneRoom == nil && !s.hasRemoteWindowsView(r) {
			http.Error(w, "请通过本机 Super Cage 窗口或当前配对手机打开客机", http.StatusForbidden)
			return
		}
		if strings.HasPrefix(r.URL.Path, "/api/") && !accountRoute && !bootstrapRoute && !strings.HasPrefix(r.URL.Path, "/api/diagnostics") && !(r.Method == "GET" && r.URL.Path == "/api/appearance") {
			epoch, unlocked := s.account.accessFor(trustedDesktop, phoneRoom != nil)
			if !unlocked {
				http.Error(w, "Super Cage 已锁定，请先登录", http.StatusLocked)
				return
			}
			ctx, cancel := context.WithCancel(r.Context())
			ctx = context.WithValue(ctx, accountEpochKey{}, epoch)
			stop := context.AfterFunc(epoch, cancel)
			defer func() { stop(); cancel() }()
			if phoneRoom != nil {
				stopPhone := context.AfterFunc(phoneRoom, cancel)
				defer stopPhone()
			}
			r = r.WithContext(ctx)
		}
		// The local SSH entry's socket ends through entryServe, which lets
		// its terminal sessions write their reset first; a deadline set here
		// on a lock or a quit would cut it before.
		if r.URL.Path != "/api/entry/ssh" {
			defer interruptHTTPOnCancel(w, r)()
		}
		response := &diagnosticResponse{ResponseWriter: w}
		w = response
		defer func() {
			if response.status >= 400 && r.URL.Path != "/api/diagnostics/events" {
				_ = diagnostics.New(s.profile).Record("warn", "http", fmt.Sprintf("%s %s returned %d", r.Method, r.Pattern, response.status))
			}
		}()
		defer func() {
			if failure := recover(); failure != nil {
				diagnostics.Log("error", "http", fmt.Sprintf("handler panic: %v\n%s", failure, debug.Stack()))
				panic(failure)
			}
		}()
		if !storageRecoveryRoute(r) {
			if err := s.requireStorageReady(); err != nil {
				http.Error(w, err.Error(), http.StatusConflict)
				return
			}
		}
		mux.ServeHTTP(w, r)
	})
}
func readJSON(w http.ResponseWriter, r *http.Request, v any, limits ...int64) bool {
	if !strings.HasPrefix(r.Header.Get("Content-Type"), "application/json") {
		http.Error(w, "需要 JSON 请求", 415)
		return false
	}
	limit := int64(64 << 10)
	if len(limits) > 0 {
		limit = limits[0]
	}
	d := json.NewDecoder(http.MaxBytesReader(w, r.Body, limit))
	d.DisallowUnknownFields()
	if err := d.Decode(v); err != nil {
		http.Error(w, "请求格式无效", 400)
		return false
	}
	var extra any
	if d.Decode(&extra) != io.EOF {
		http.Error(w, "请求格式无效", 400)
		return false
	}
	return true
}
func jsonReply(w http.ResponseWriter, v any) {
	w.Header().Set("Content-Type", "application/json; charset=utf-8")
	_ = json.NewEncoder(w).Encode(v)
}
func requestError(w http.ResponseWriter, err error) {
	diagnostics.Log("error", "api", fmt.Sprintf("%v; cause=%v", err, errors.Unwrap(err)))
	http.Error(w, err.Error(), http.StatusBadRequest)
}
func (s *Server) status(w http.ResponseWriter, r *http.Request) {
	if s.windowsGuest != nil && !s.storageRecoveryStatus().Required {
		s.refreshWindowsComponents()
	}
	projects, err := s.projectPaths()
	if err != nil {
		requestError(w, errors.New("无法读取项目列表，请检查项目配置"))
		return
	}
	groups, err := s.projectGroups()
	if err != nil {
		requestError(w, err)
		return
	}
	running := s.vmRunning()
	terminals := s.terminalsRevision()
	var dispatchWorkspaces []string
	if s.bridgeDispatchWindow(r) {
		dispatchWorkspaces = s.bridgeNativeMCPWorkspaces()
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	if !s.ready && running {
		s.wakeMonitorsLocked()
	}
	_, e := os.Stat(filepath.Join(s.profile, "previous-profile.json"))
	projectError := ""
	if len(s.projectErrors) > 0 {
		projectError = "部分项目文件夹尚未连接，环境和浏览器可继续使用。"
	}
	if m := s.clientMounts[s.clientWorkspace]; s.clientWorkspace != "" && (m == nil || !m.live()) {
		projectError = "当前本机项目已断开，请重新共享或选择其他项目。"
	}
	view := map[string]any{
		"projects": projects, "project_groups": groups, "ready": s.ready, "vm_running": running,
		"workspace": s.workspaceLocked(), "environment_directory": s.environmentDir(),
		"environment_identity_directory": cage.EnvironmentIdentityDir(s.profile),
		"local_vm_storage":               s.localVMStorage(), "project_error": projectError, "project_errors": s.projectErrors,
		"storage_recovery": s.storageRecoveryStatusLocked(),
		"keyboard":         s.preferences.Keyboard, "auto_timezone": s.preferences.AutoTimezone, "job": s.jobs.snapshot(),
		"location": s.location, "network_error": s.currentNetworkErrorLocked(), "can_restore": e == nil,
		"safety": s.safetyViewLocked(time.Now()), "environment_update_required": s.guestUpdateRequired, "environment_update_error": s.guestUpdateError,
		"terminals_revision":       terminals,
		"manual_browser_available": s.manualBrowserAvailable(),
	}
	s.clientPresenceViewLocked(view)
	if len(dispatchWorkspaces) > 0 {
		view["bridge_dispatch_workspace"] = dispatchWorkspaces[0]
		view["bridge_dispatch_workspaces"] = dispatchWorkspaces
	}
	if s.windowsGuest != nil {
		view["guest_system"] = guestos.Windows11
		if s.windowsGuest.Remote() {
			view["guest_system"] = "windows-remote"
			view["workspace"] = s.windowsState.Home
			view["projects"] = []string{}
			view["project_groups"] = []projectGroup{}
			view["workload_ready"] = false
		}
		view["guest_capabilities"] = s.windowsCapabilitiesLocked()
		view["location"] = nil
		if s.safety.Gate == nil && view["network_error"] == "" {
			view["network_error"] = "Windows 客机网络组件尚未连接，外网保持关闭"
		}
	} else if s.macosGuest != nil {
		view["guest_system"] = guestos.MacOS
	} else if system, err := s.installedLinuxSystem(); err != nil {
		view["guest_system_error"] = err.Error()
	} else if system != guestos.Debian13 {
		view["guest_system"] = system
	}
	jsonReply(w, view)
}
func (s *Server) getSettings(w http.ResponseWriter, r *http.Request) {
	c, err := loadConfig(s.configPath)
	if err != nil {
		requestError(w, err)
		return
	}
	s.mu.Lock()
	p := s.preferences
	s.mu.Unlock()
	jsonReply(w, settingsView(c, p))
}
func (s *Server) proposed(w http.ResponseWriter, r *http.Request) (savedProfile, bool) {
	var input Settings
	// Older clients omit preferences introduced after their release.
	s.mu.Lock()
	input.MobileRelay = s.preferences.MobileRelay
	input.BalancedDisplay = s.preferences.BalancedDisplay
	input.ProjectFileCache = s.preferences.ProjectFileCache
	input.TransferAllowUnclean = s.preferences.TransferAllowUnclean
	input.Clock12Hour = s.preferences.Clock12Hour
	input.BrowserHomeURL = browserHomeURL(s.preferences)
	input.ScienceHostRender = s.preferences.ScienceHostRender
	s.mu.Unlock()
	if !readJSON(w, r, &input) {
		return savedProfile{}, false
	}
	old, err := loadConfig(s.configPath)
	if err != nil {
		requestError(w, err)
		return savedProfile{}, false
	}
	c, p, err := proposedSettings(input, old, s.profile)
	if err != nil {
		requestError(w, err)
		return savedProfile{}, false
	}
	return savedProfile{c, p}, true
}
func (s *Server) probe(w http.ResponseWriter, r *http.Request) {
	v, ok := s.proposed(w, r)
	if !ok {
		return
	}
	if err := v.Config.RequireManagedProxy(s.profile); err != nil {
		requestError(w, err)
		return
	}
	loc, err := probeLocation(r.Context(), v.Config)
	if finishErr := s.finishLocationProbe(v.Config, loc, err); finishErr != nil {
		requestError(w, finishErr)
		return
	}
	if err != nil {
		requestError(w, err)
		return
	}
	jsonReply(w, loc)
}
func (s *Server) saveSettings(w http.ResponseWriter, r *http.Request) {
	v, ok := s.proposed(w, r)
	if !ok {
		return
	}
	kind := "settings"
	old, err := loadConfig(s.configPath)
	s.mu.Lock()
	previous := s.preferences
	s.mu.Unlock()
	if err == nil && old == v.Config && previous.AutoTimezone == v.Preferences.AutoTimezone && previous.AutoLanguage == v.Preferences.AutoLanguage && previous.Workspace != v.Preferences.Workspace {
		kind = "project"
	}
	s.launch(w, kind, func() error {
		s.mu.Lock()
		v.Preferences.BrowserHomeURL = s.preferences.BrowserHomeURL
		// Changed only through POST /api/claude-science/host-render.
		v.Preferences.ScienceHostRender = s.preferences.ScienceHostRender
		s.mu.Unlock()
		return s.apply(v, true)
	})
}
func (s *Server) restore(w http.ResponseWriter, r *http.Request) {
	var v savedProfile
	b, e := os.ReadFile(filepath.Join(s.profile, "previous-profile.json"))
	if e != nil || json.Unmarshal(b, &v) != nil {
		requestError(w, errors.New("没有可恢复的配置"))
		return
	}
	s.launch(w, "restore", func() error {
		if err := s.apply(v, false); err != nil {
			return err
		}
		return s.startEnvironment(false)
	})
}
func (s *Server) start(w http.ResponseWriter, r *http.Request) {
	var input guestInstallRequest
	if r.ContentLength != 0 && !readJSON(w, r, &input) {
		return
	}
	if input.GuestProfile != nil {
		if err := input.GuestProfile.Validate(); err != nil {
			requestError(w, err)
			return
		}
		if s.windowsGuest != nil || s.macosGuest != nil {
			http.Error(w, "已有客机不能替换创建配置", http.StatusConflict)
			return
		}
	}
	if s.windowsGuest != nil {
		if input.System != "" && input.System != guestos.Windows11 {
			http.Error(w, "此配置已绑定 Windows 客机", http.StatusConflict)
			return
		}
		s.launch(w, "start", s.startWindowsGuest)
		return
	}
	if s.macosGuest != nil {
		if input.System != "" && input.System != guestos.MacOS {
			http.Error(w, "此配置已绑定 macOS 客机", http.StatusConflict)
			return
		}
		s.launch(w, "start", s.startMacOSGuest)
		return
	}
	if input.System == guestos.MacOS {
		pending, err := guestos.LoadInstallation(s.profile)
		if err != nil {
			requestError(w, err)
			return
		}
		if pending != nil && pending.System == guestos.MacOS {
			if recovery, loadErr := guestos.LoadMacOSInstallRecovery(s.profile); loadErr != nil {
				requestError(w, loadErr)
				return
			} else if recovery != nil {
				s.resumePendingMacOSInstall(w, r, pending.ID)
				return
			}
		}
	}
	if input.System == guestos.MacOS || input.System == guestos.Windows11 || input.CloneKey != "" {
		s.beginGuestInstall(w, r, input)
		return
	}
	pending, err := guestos.LoadInstallation(s.profile)
	if err != nil {
		http.Error(w, "客户机安装记录无法读取，请保留现有数据", http.StatusConflict)
		return
	}
	if pending != nil && pending.System == guestos.MacOS {
		unstarted, err := guestos.UnstartedInstallation(s.profile, *pending)
		if err != nil {
			requestError(w, err)
			return
		}
		if unstarted {
			input.System = pending.System
			s.beginGuestInstall(w, r, input)
		} else {
			s.resumePendingMacOSInstall(w, r, pending.ID)
		}
		return
	}
	if pending != nil && !hostimage.IsLinux(pending.System) {
		http.Error(w, "已有原生客户机安装，请继续原安装", http.StatusConflict)
		return
	}
	if pending != nil && input.System != "" && pending.System != input.System {
		http.Error(w, "此环境已绑定所选 Linux 系统，请继续原安装", http.StatusConflict)
		return
	}
	if pending != nil {
		input.System = pending.System
		s.beginGuestInstall(w, r, input)
		return
	}
	boundSystem, err := s.installedLinuxSystem()
	if err != nil {
		requestError(w, err)
		return
	}
	if input.System != "" && input.System != boundSystem {
		if canInstallCatalogLinux(input.System) {
			s.beginGuestInstall(w, r, input)
		} else {
			http.Error(w, "当前环境无法启动所选客户机系统，请保留原环境并重新检查安装选择", http.StatusConflict)
		}
		return
	}
	s.launch(w, "start", s.startRun(input.GuestProfile, input.System))
}

// startRun is the start job of an installed guest. The phone's start and
// restart use it with no installation input, like the desktop's start.
func (s *Server) startRun(options *guestprofile.Options, system string) func() error {
	if s.windowsGuest != nil {
		return s.startWindowsGuest
	}
	if s.macosGuest != nil {
		return s.startMacOSGuest
	}
	return func() error {
		if err := s.prepareGuestProfile(options, system); err != nil {
			return err
		}
		if err := s.prepareEnvironment(); err != nil {
			return err
		}
		if err := s.startEnvironment(true); err != nil {
			return err
		}
		s.browserDataAutoClean("start")
		return nil
	}
}
func (s *Server) stop(w http.ResponseWriter, r *http.Request) {
	s.requestStop(w, false)
}

func (s *Server) requestStop(w http.ResponseWriter, logout bool) {
	s.requestStopWith(w, logout, func(w http.ResponseWriter, job Job) { jsonReply(w, job) })
}

func (s *Server) requestStopWith(w http.ResponseWriter, logout bool, reply func(http.ResponseWriter, Job)) {
	if err := s.requireStorageReady(); err != nil {
		http.Error(w, err.Error(), http.StatusConflict)
		return
	}
	s.stopEnvironmentOwners()
	jobID := s.jobs.cancelRunning()
	if jobID != "" {
		_ = cage.RequestJobStop(s.profile, jobID)
	}
	s.pauseNetworkForStop()
	kind := "stop"
	if logout {
		kind = "logout"
	}
	s.launchJob(w, kind, s.stopEnvironment, reply)
}

// stopEnvironmentOwners asks the cage processes that own the environment to stop.
func (s *Server) stopEnvironmentOwners() {
	for _, name := range []string{cage.InstanceName(s.profile, s.environmentDir()), "base-building"} {
		if owner := cage.InstanceJobID(filepath.Join(s.profile, "state"), name); owner != "" {
			_ = cage.RequestJobStop(s.profile, owner)
		}
	}
}

// pauseNetworkForStop closes the network before a stop job runs.
func (s *Server) pauseNetworkForStop() {
	if s.macosGuest != nil {
		// Stopping the guest revokes its current grant. A user's saved pause
		// remains distinct so the next Mac start can honor the same intent.
		_ = s.revokeNetworkNow("正在停止环境", false)
	} else if s.windowsGuest == nil {
		_ = s.pauseNetworkNow("正在停止环境")
	}
}

func (s *Server) cookieName() string { u, _ := url.Parse(s.origin); return cookieName + "_" + u.Port() }

func (s *Server) issueTicket() string {
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.tickets == nil {
		s.tickets = map[string]time.Time{}
	}
	for token, expires := range s.tickets {
		if time.Now().After(expires) {
			delete(s.tickets, token)
		}
	}
	token := randomToken()
	s.tickets[token] = time.Now().Add(time.Minute)
	return token
}
func (s *Server) consumeTicket(token string) bool {
	s.mu.Lock()
	defer s.mu.Unlock()
	expires, ok := s.tickets[token]
	delete(s.tickets, token)
	return ok && time.Now().Before(expires)
}
