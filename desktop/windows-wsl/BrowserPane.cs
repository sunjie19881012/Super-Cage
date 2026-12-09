using System.ComponentModel;
using System.Diagnostics;
using System.Drawing.Drawing2D;
using System.Text.Json;
using Microsoft.Web.WebView2.Core;
using Microsoft.Web.WebView2.WinForms;

namespace Cage.Wsl;

internal sealed class BrowserPane : UserControl
{
    private const string ConversationMessage = "cage-wsl-conversation";
    private readonly Uri address;
    private readonly bool workbench;
    private readonly bool smoke;
    private readonly Action toggleSidebar;
    private readonly Func<Task<Uri?>>? browserEntry;
    private ShellWebView browser;
    private readonly PaneStatus overlay;
    private CoreWebView2Environment? environment;
    private CoreWebView2DevToolsProtocolEventReceiver? exceptionReceiver;
    private Uri navigationOrigin;
    private string? appearanceScript;
    private Task? opening;
    private ulong navigation;
    private string? dashboardConversation;
    private bool loaded, domReady, replaceBrowser;

    internal BrowserPane(Uri address, string profile, bool workbench, bool smoke, bool dark, Action toggleSidebar,
        Func<Task<Uri?>>? browserEntry = null)
    {
        this.address = address;
        navigationOrigin = address;
        this.workbench = workbench;
        this.smoke = smoke;
        this.toggleSidebar = toggleSidebar;
        this.browserEntry = browserEntry;
        Dock = DockStyle.Fill;
        Profile = profile;
        browser = MakeBrowser(ChromeStyle.Defaults(dark).Paper);
        overlay = new PaneStatus { Dock = DockStyle.Fill };
        overlay.RetryRequested += () => RetryRequested?.Invoke();
        Controls.Add(browser);
        Controls.Add(overlay);
        Restyle(ChromeStyle.Defaults(dark));
        Loading();
    }

    internal event Action? RetryRequested;
    internal event Action<ChromeStyle>? AppearanceChanged;
    internal event Action<string?>? ConversationChanged;
    internal event Action? PageOpened;
    internal string Profile { get; }
    internal bool Ready => loaded && domReady && browser.CoreWebView2 is not null;
    internal string Title => browser.CoreWebView2?.DocumentTitle ?? "";
    internal bool OriginMatched => browser.CoreWebView2 is { } core && WslOptions.InOrigin(navigationOrigin, core.Source);
    [DesignerSerializationVisibility(DesignerSerializationVisibility.Hidden)]
    internal string? Failure { get; private set; }
    [DesignerSerializationVisibility(DesignerSerializationVisibility.Hidden)]
    internal int ScriptErrors { get; private set; }
    [DesignerSerializationVisibility(DesignerSerializationVisibility.Hidden)]
    internal int ProcessFailures { get; private set; }
    [DesignerSerializationVisibility(DesignerSerializationVisibility.Hidden)]
    internal bool TicketProvided { get; private set; }
    [DesignerSerializationVisibility(DesignerSerializationVisibility.Hidden)]
    internal int SessionExchangeHttp { get; private set; }

    private ShellWebView MakeBrowser(Color paper) => new(toggleSidebar)
    {
        Dock = DockStyle.Fill, Visible = false, DefaultBackgroundColor = paper,
        CreationProperties = new CoreWebView2CreationProperties { UserDataFolder = Profile }
    };

    internal void Restyle(ChromeStyle colors)
    {
        BackColor = colors.Paper;
        if (!browser.IsDisposed) browser.DefaultBackgroundColor = colors.Paper;
        overlay.Restyle(colors);
    }

    internal void Loading()
    {
        Failure = null;
        overlay.Update(workbench ? "正在连接 Super Cage" : "正在连接 Agent指挥中心", "", loading: true);
        overlay.Visible = true;
        overlay.BringToFront();
    }

    internal void ShowBootstrapProgress(BootstrapStage stage)
    {
        if (IsDisposed) return;
        overlay.Update(stage.Title, stage.Detail, loading: true, stage.Number);
    }

    internal void ShowError(string details, string? code = null)
    {
        Failure = code ?? details;
        loaded = domReady = false;
        if (workbench) ConversationChanged?.Invoke(null);
        browser.Visible = false;
        overlay.Update(workbench ? "工作台暂时无法连接" : "Agent指挥中心暂时不可用", details, loading: false);
        overlay.Visible = true;
        overlay.BringToFront();
    }

    internal Task Open() => opening ??= OpenCore();

    internal void SetDashboardConversation(string? sessionId)
    {
        if (dashboardConversation == sessionId) return;
        dashboardConversation = sessionId;
        PublishDashboardConversation();
    }

    private void PublishDashboardConversation()
    {
        if (workbench || !Ready || browser.CoreWebView2 is not { } core || !WslOptions.InOrigin(navigationOrigin, core.Source)) return;
        core.PostWebMessageAsJson(JsonSerializer.Serialize(new { kind = ConversationMessage, sessionId = dashboardConversation }));
    }

    internal static bool TryReadConversation(string json, out string? sessionId)
    {
        sessionId = null;
        if (json.Length > 256) return false;
        try
        {
            using var message = JsonDocument.Parse(json);
            var data = message.RootElement;
            if (data.ValueKind != JsonValueKind.Object || !data.TryGetProperty("kind", out var kind)
                || kind.ValueKind != JsonValueKind.String || kind.GetString() != ConversationMessage
                || !data.TryGetProperty("sessionId", out var value)) return false;
            if (value.ValueKind == JsonValueKind.Null) return true;
            if (value.ValueKind != JsonValueKind.String || value.GetString() is not { Length: 36 } id
                || !Guid.TryParseExact(id, "D", out var conversation)) return false;
            sessionId = conversation.ToString("D");
            return true;
        }
        catch (JsonException) { return false; }
    }

    internal async Task<int> WorkbenchSessionStatus()
    {
        if (!workbench || !Ready || !OriginMatched || browser.CoreWebView2 is not { } core) return 0;
        var reply = await core.CallDevToolsProtocolMethodAsync("Runtime.evaluate",
            """
            {"expression":"(async()=>{const r=await fetch('/api/client/context',{cache:'no-store'});const context=r.ok?await r.json():{};const headers=context.connection_id?{'X-Cage-Connection':context.connection_id}:{};return (await fetch('/api/settings',{cache:'no-store',headers})).status;})().catch(()=>0)","awaitPromise":true,"returnByValue":true}
            """);
        using var json = JsonDocument.Parse(reply);
        return json.RootElement.TryGetProperty("result", out var result)
            && result.TryGetProperty("value", out var value) && value.TryGetInt32(out int status) ? status : 0;
    }

    internal async Task PaintPreview(Graphics graphics, Point offset)
    {
        if (!browser.Visible || browser.CoreWebView2 is not { } core) return;
        using var png = new MemoryStream();
        await core.CapturePreviewAsync(CoreWebView2CapturePreviewImageFormat.Png, png);
        png.Position = 0;
        using var image = Image.FromStream(png);
        Rectangle bounds = browser.RectangleToScreen(browser.ClientRectangle);
        bounds.Offset(-offset.X, -offset.Y);
        graphics.DrawImage(image, bounds);
    }

    private async Task OpenCore()
    {
        // Ensure the shared task is set before a cached WebView completes synchronously.
        await Task.Yield();
        if (IsDisposed) return;
        Loading();
        try
        {
            if (replaceBrowser)
            {
                replaceBrowser = false;
                browser.Dispose();
                environment = null;
                appearanceScript = null;
                browser = MakeBrowser(BackColor);
                Controls.Add(browser);
                overlay.BringToFront();
            }
            if (browser.CoreWebView2 is null)
            {
                await browser.EnsureCoreWebView2Async();
                if (IsDisposed || browser.CoreWebView2 is not { } core) return;
                environment = core.Environment;
                core.Settings.AreDefaultContextMenusEnabled = true;
                core.Settings.AreHostObjectsAllowed = false;
                core.Settings.IsWebMessageEnabled = true;
                Wire(core);
                if (smoke)
                {
                    exceptionReceiver = core.GetDevToolsProtocolEventReceiver("Runtime.exceptionThrown");
                    exceptionReceiver.DevToolsProtocolEventReceived += (_, _) => ScriptErrors++;
                    await core.CallDevToolsProtocolMethodAsync("Runtime.enable", "{}");
                }
            }
            Uri target = browserEntry == null ? address : await browserEntry() ?? address;
            if (!IsDisposed && browser.CoreWebView2 is { } page)
            {
                var origin = new Uri(target.GetLeftPart(UriPartial.Authority));
                if (workbench && (appearanceScript == null || !WslOptions.InOrigin(navigationOrigin, origin.AbsoluteUri)))
                {
                    if (appearanceScript != null) page.RemoveScriptToExecuteOnDocumentCreated(appearanceScript);
                    appearanceScript = null;
                    appearanceScript = await page.AddScriptToExecuteOnDocumentCreatedAsync(ChromeStyle.AppearanceScript(origin));
                    if (IsDisposed) return;
                }
                navigationOrigin = origin;
                loaded = domReady = false;
                TicketProvided = workbench && target.Fragment.Length == 65;
                SessionExchangeHttp = 0;
                page.Navigate(target.AbsoluteUri);
            }
        }
        catch (OperationCanceledException) { }
        catch (WebView2RuntimeNotFoundException)
        {
            if (!IsDisposed) ShowError("请安装 Microsoft Edge WebView2 Runtime，再重试。", "webview2_missing");
        }
        catch (BootstrapException error)
        {
            if (!IsDisposed) ShowError(error.Message, "bootstrap_failed");
        }
        catch (Exception error) when (error is System.Runtime.InteropServices.COMException or InvalidOperationException
            or IOException or UnauthorizedAccessException)
        {
            if (!IsDisposed) ShowError("无法启动浏览器组件。请重试，或检查 WebView2 Runtime。", error.GetType().Name);
        }
        finally { opening = null; }
    }

    private void Wire(CoreWebView2 core)
    {
        core.NavigationStarting += (_, args) =>
        {
            if (!WslOptions.InOrigin(navigationOrigin, args.Uri))
            {
                args.Cancel = true;
                return;
            }
            if (navigation != args.NavigationId)
            {
                loaded = domReady = false;
                navigation = args.NavigationId;
                if (workbench) ConversationChanged?.Invoke(null);
            }
        };
        core.DOMContentLoaded += (_, args) => { if (args.NavigationId == navigation) domReady = true; };
        core.NavigationCompleted += (_, args) =>
        {
            if (IsDisposed || args.NavigationId != navigation) return;
            if (!args.IsSuccess || args.HttpStatusCode >= 400)
            {
                ShowError(workbench ? "请确认 WSL Super Cage 正在运行，然后重试连接。"
                    : "请确认本机 Agent指挥中心正在运行，然后重试。",
                    args.HttpStatusCode >= 400 ? "HTTP " + args.HttpStatusCode : args.WebErrorStatus.ToString());
                return;
            }
            Failure = null;
            loaded = true;
            browser.Visible = true;
            overlay.Visible = false;
            PublishDashboardConversation();
            PageOpened?.Invoke();
        };
        core.PermissionRequested += (_, args) =>
        {
            args.SavesInProfile = false;
            args.State = workbench && args.PermissionKind == CoreWebView2PermissionKind.ClipboardRead
                && WslOptions.InOrigin(navigationOrigin, args.Uri) ? CoreWebView2PermissionState.Allow : CoreWebView2PermissionState.Deny;
        };
        core.NewWindowRequested += (_, args) =>
        {
            args.Handled = true;
            if (args.IsUserInitiated && WslOptions.TryWebUrl(args.Uri, out Uri? url))
            {
                try { Process.Start(new ProcessStartInfo(url!.AbsoluteUri) { UseShellExecute = true })?.Dispose(); }
                catch (System.ComponentModel.Win32Exception) { /* The desktop has no usable default handler. */ }
            }
        };
        core.ProcessFailed += (_, args) =>
        {
            ProcessFailures++;
            if (args.ProcessFailedKind is CoreWebView2ProcessFailedKind.BrowserProcessExited
                or CoreWebView2ProcessFailedKind.RenderProcessExited)
            {
                ShowError("浏览器组件已中断，请重试连接。", args.ProcessFailedKind.ToString());
                replaceBrowser = args.ProcessFailedKind == CoreWebView2ProcessFailedKind.BrowserProcessExited;
            }
        };
        if (workbench)
        {
            core.WebMessageReceived += (_, args) =>
            {
                if (!WslOptions.InOrigin(navigationOrigin, args.Source)) return;
                string message = args.WebMessageAsJson;
                if (TryReadConversation(message, out var sessionId)) ConversationChanged?.Invoke(sessionId);
                else if (ChromeStyle.FromWebMessage(message) is { } style) AppearanceChanged?.Invoke(style);
            };
            if (smoke) core.WebResourceResponseReceived += (_, args) =>
            {
                if (args.Request.Method == "POST" && WslOptions.InOrigin(navigationOrigin, args.Request.Uri)
                    && new Uri(args.Request.Uri).AbsolutePath == "/api/session")
                    SessionExchangeHttp = args.Response.StatusCode;
            };
        }
    }

    internal async Task<bool> CloseBrowser()
    {
        if (environment is not { } active || browser.IsDisposed) return true;
        var finished = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
        void BrowserExited(object? sender, CoreWebView2BrowserProcessExitedEventArgs args) => finished.TrySetResult();
        active.BrowserProcessExited += BrowserExited;
        try
        {
            browser.Dispose();
            await finished.Task.WaitAsync(TimeSpan.FromSeconds(7));
            return true;
        }
        catch (TimeoutException) { return false; }
        finally { active.BrowserProcessExited -= BrowserExited; }
    }

    private sealed class ShellWebView(Action toggleSidebar) : WebView2
    {
        protected override bool ProcessCmdKey(ref Message message, Keys keys)
        {
            if (keys == WslWindow.SidebarShortcut) { toggleSidebar(); return true; }
            return base.ProcessCmdKey(ref message, keys);
        }
    }
}

internal sealed class PaneStatus : Panel
{
    private ChromeStyle colors = ChromeStyle.Initial();
    private readonly ChromeButton retry;
    private readonly Font heading = new("Microsoft YaHei UI", 13, FontStyle.Bold);
    private readonly Font detailFont = new("Microsoft YaHei UI", 9);
    private readonly System.Windows.Forms.Timer animation = new() { Interval = 32 };
    private readonly Stopwatch elapsed = new();
    private string title = "", detail = "";
    private Rectangle card;
    private bool busy;
    private int phase;
    private double progress;

    internal PaneStatus()
    {
        DoubleBuffered = true;
        retry = new ChromeButton { Text = "重试启动", Primary = true, Font = detailFont };
        retry.Click += (_, _) => RetryRequested?.Invoke();
        Controls.Add(retry);
        animation.Tick += (_, _) =>
        {
            double target = ((phase - 1) + Math.Min(0.9, elapsed.Elapsed.TotalSeconds / 16 + 0.25)) / 4;
            progress += (target - progress) * 0.18;
            Invalidate(card);
        };
        VisibleChanged += (_, _) => UpdateAnimation();
    }

    internal event Action? RetryRequested;
    internal void Update(string title, string detail, bool loading, int phase = 0)
    {
        this.title = title;
        this.detail = detail;
        busy = loading;
        if (this.phase == 0 && phase > 0) { elapsed.Restart(); progress = 0; }
        this.phase = phase;
        UpdateAnimation();
        AccessibleName = title;
        retry.Visible = !busy;
        Place();
        Invalidate();
    }

    private void UpdateAnimation()
    {
        if (!Disposing && !IsDisposed) animation.Enabled = Visible && phase > 0 && busy;
    }

    internal void Restyle(ChromeStyle style)
    {
        colors = style;
        BackColor = style.Paper;
        retry.Restyle(style);
        Invalidate();
    }

    private int Px(int logical) => ShellWindowState.ToPixels(logical, DeviceDpi);
    protected override void OnResize(EventArgs e) { base.OnResize(e); Place(); }

    private void Place()
    {
        if (retry is null || Width < 4 || Height < 4) return;
        int width = Math.Max(1, Math.Min(Px(390), Width - Px(32)));
        int height = Math.Max(1, Math.Min(Px(phase > 0 || !busy ? 186 : 85), Height - Px(24)));
        card = new Rectangle((Width - width) / 2, (Height - height) / 2, width, height);
        retry.Bounds = new Rectangle(card.Left + Px(22), card.Bottom - Px(53), Px(104), Px(33));
    }

    protected override void OnPaint(PaintEventArgs e)
    {
        base.OnPaint(e);
        if (card.Width < 12 || card.Height < 12) return;
        var g = e.Graphics;
        g.SmoothingMode = SmoothingMode.AntiAlias;
        using var fill = new SolidBrush(colors.Card);
        using var line = new Pen(colors.Line);
        var rounding = new Size(Px(12), Px(12));
        g.FillRoundedRectangle(fill, card, rounding);
        g.DrawRoundedRectangle(line, card, rounding);
        var textArea = Rectangle.Inflate(card, -Px(22), -Px(18));
        TextRenderer.DrawText(g, title, heading, textArea, colors.Ink,
            TextFormatFlags.WordBreak | TextFormatFlags.NoPadding);
        if (busy && phase == 0) return;
        textArea.Y += Px(39);
        textArea.Height = Math.Max(1, card.Bottom - Px(phase > 0 ? 56 : 66) - textArea.Y);
        TextRenderer.DrawText(g, detail, detailFont, textArea, colors.Muted,
            TextFormatFlags.WordBreak | TextFormatFlags.NoPadding);
        if (phase > 0)
        {
            int x = textArea.Left, y = card.Bottom - Px(49), width = textArea.Width;
            using var track = new SolidBrush(colors.Line);
            using var fillProgress = new SolidBrush(colors.Accent);
            g.FillRectangle(track, x, y, width, Px(3));
            g.FillRectangle(fillProgress, x, y, (int)Math.Round(width * progress), Px(3));
            TextRenderer.DrawText(g, $"第 {phase} / 6 步    已用时 {(int)elapsed.Elapsed.TotalSeconds} 秒",
                detailFont, new Point(x, y + Px(12)), colors.Muted, TextFormatFlags.NoPadding);
        }
    }

    protected override void Dispose(bool disposing)
    {
        if (disposing) animation.Dispose();
        base.Dispose(disposing);
        if (disposing) { heading.Dispose(); detailFont.Dispose(); }
    }
}
