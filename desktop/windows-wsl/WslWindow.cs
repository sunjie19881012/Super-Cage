using System.ComponentModel;
using System.Diagnostics;
using System.Drawing.Imaging;
using System.Runtime.InteropServices;
using System.Text.Json;
using Cage.Windows;

namespace Cage.Wsl;

internal sealed class WslWindow : Form
{
    internal const Keys SidebarShortcut = Keys.Control | Keys.Shift | Keys.B;

    private readonly WslOptions options;
    private readonly string statePath;
    private readonly ShellWindowState saved;
    private readonly bool smoke;
    private readonly HairlineSplit split = new() { Dock = DockStyle.Fill };
    private readonly Panel rail = new() { Dock = DockStyle.Right };
    private readonly Panel header = new() { Dock = DockStyle.Top };
    private readonly Label headerTitle = new() { Text = "Agent指挥中心", TextAlign = ContentAlignment.MiddleLeft };
    private readonly ChromeButton refresh = new() { Symbol = ShellIcon.Refresh, AccessibleName = "刷新 Agent指挥中心" };
    private readonly ChromeButton collapse = new() { Symbol = ShellIcon.Collapse, AccessibleName = "收起 Agent指挥中心" };
    private readonly ChromeButton expand = new() { Symbol = ShellIcon.Expand, Outline = true, AccessibleName = "展开 Agent指挥中心" };
    private readonly ToolTip tips = new();
    private readonly TrayMenu trayMenu = new();
    private readonly ToolStripMenuItem traySidebar = new();
    private readonly NotifyIcon? tray;
    private readonly BrowserPane workbench, dashboard;
    private readonly DashboardLauncher launcher = DashboardLauncher.Create();
    private readonly CancellationTokenSource lifetime = new();
    private readonly Font headerFont = new("Microsoft YaHei UI", 9);
    private ChromeStyle palette = ChromeStyle.Initial();
    private int width, appearanceSamples;
    private bool adjusting, draggingSidebar, exiting, sidebarOpen;
    private Task? dashboardOpening;
    private readonly List<string> entryCheck = [];
    private WslBootstrapper? bootstrap;
    private WorkbenchEntry? pendingEntry;
    private Task? environmentCheck;
    private string? environmentConnection, environmentFailure;
    private bool environmentReady;
    private long ticketMilliseconds;

    internal WslWindow(WslOptions options, string root)
    {
        this.options = options;
        smoke = options.SmokeOutput != null;
        statePath = Path.Combine(root, "window-state.json");
        saved = ShellWindowState.Read(statePath);
        width = saved.SidebarWidth;
        sidebarOpen = smoke || (!options.NoSidebar && saved.SidebarOpen);
        Text = "Super Cage WSL";
        AutoScaleMode = AutoScaleMode.Dpi;
        AutoScaleDimensions = new SizeF(96, 96);
        StartPosition = FormStartPosition.Manual;
        Icon = Icon.ExtractAssociatedIcon(Application.ExecutablePath) ?? SystemIcons.Application;
        Screen screen = saved.Placement is { } prior ? Screen.FromPoint(new Point(prior.X, prior.Y)) : Screen.FromPoint(Cursor.Position);
        MinimumSize = WindowLayout.Minimum(screen.WorkingArea, DeviceDpi);
        Bounds = saved.Bounds(screen.WorkingArea, DeviceDpi);
        if (saved.Placement?.Maximized == true && !smoke) WindowState = FormWindowState.Maximized;
        string profile = smoke ? Path.Combine(root, "smoke", Guid.NewGuid().ToString("N")) : root;
        workbench = new BrowserPane(options.Cage, Path.Combine(profile, "WorkbenchWebView"), true, smoke, palette.Dark,
            ToggleSidebar, OpenWorkbenchEntry);
        dashboard = new BrowserPane(options.Dashboard, Path.Combine(profile, "DashboardWebView"), false, smoke, palette.Dark, ToggleSidebar);

        headerTitle.Font = headerFont;
        header.Controls.AddRange([headerTitle, refresh, collapse]);
        header.Paint += (_, e) =>
        {
            using var line = new Pen(palette.Line);
            e.Graphics.DrawLine(line, 0, header.Height - 1, header.Width, header.Height - 1);
        };
        header.SizeChanged += (_, _) => PlaceHeader();
        rail.Controls.Add(expand);
        split.Panel1.Controls.Add(workbench);
        split.Panel2.Controls.Add(dashboard);
        split.Panel2.Controls.Add(header);
        Controls.Add(split);
        Controls.Add(rail);
        tips.SetToolTip(refresh, "刷新 Agent指挥中心");
        tips.SetToolTip(collapse, "收起 Agent指挥中心 (Ctrl+Shift+B)");
        tips.SetToolTip(expand, "展开 Agent指挥中心 (Ctrl+Shift+B)");
        refresh.Click += (_, _) => _ = OpenDashboard(force: true);
        collapse.Click += (_, _) => SetSidebar(false);
        expand.Click += (_, _) => SetSidebar(true);
        workbench.RetryRequested += () => _ = workbench.Open();
        workbench.PageOpened += ContinueWorkbenchStartup;
        workbench.ConversationChanged += dashboard.SetDashboardConversation;
        dashboard.RetryRequested += () => _ = OpenDashboard(force: true);
        workbench.AppearanceChanged += colors => { appearanceSamples++; ApplyColors(colors); };
        split.SplitterMoving += (_, _) => { if (!adjusting && sidebarOpen) draggingSidebar = true; };
        split.SplitterMoved += (_, _) =>
        {
            if (draggingSidebar && !adjusting && sidebarOpen && !split.Panel2Collapsed && split.Panel2.Width > 0)
                width = Math.Clamp(ShellWindowState.ToLogical(split.Panel2.Width, DeviceDpi),
                    ShellWindowState.MinimumSidebarWidth, ShellWindowState.MaximumSidebarWidth);
            draggingSidebar = false;
        };
        DpiChanged += (_, _) =>
        {
            MinimumSize = WindowLayout.Minimum(Screen.FromControl(this).WorkingArea, DeviceDpi);
            PlaceChrome();
            ResizeSidebar();
        };
        split.SizeChanged += (_, _) => { if (IsHandleCreated) ResizeSidebar(); };
        if (!smoke)
        {
            traySidebar.Click += (_, _) => ToggleSidebar();
            trayMenu.Items.Add(new ToolStripMenuItem("打开工作台", null, (_, _) => Reveal()));
            trayMenu.Items.Add(traySidebar);
            trayMenu.Items.Add(new ToolStripSeparator());
            trayMenu.Items.Add(new ToolStripMenuItem("刷新克小姐", null, (_, _) => _ = workbench.Open()));
            trayMenu.Items.Add(new ToolStripMenuItem("刷新 Agent指挥中心", null, (_, _) => _ = OpenDashboard(force: true)));
            trayMenu.Items.Add(new ToolStripSeparator());
            trayMenu.Items.Add(new ToolStripMenuItem("退出", null, (_, _) => { exiting = true; Close(); }));
            tray = new NotifyIcon { Text = Text, Icon = Icon, ContextMenuStrip = trayMenu, Visible = true };
            tray.DoubleClick += (_, _) => Reveal();
        }
        Shown += async (_, _) =>
        {
            PlaceChrome();
            ApplyColors(palette);
            SetSidebar(sidebarOpen, load: !smoke);
            if (smoke) await RunSmoke();
            else await workbench.Open();
        };
    }

    [DesignerSerializationVisibility(DesignerSerializationVisibility.Hidden)]
    internal bool SmokePassed { get; private set; }

    private async Task<Uri?> OpenWorkbenchEntry()
    {
        pendingEntry = null;
        if (!WslBootstrapper.AppliesTo(options.Cage))
        {
            if (smoke) entryCheck.Add("explicit_url");
            return null;
        }
        var watch = Stopwatch.StartNew();
        var paths = WslLaunchPaths.Resolve(AppContext.BaseDirectory, Environment.GetEnvironmentVariable, File.Exists);
        bootstrap = new WslBootstrapper(paths, new WslLaunchRuntime());
        try
        {
            pendingEntry = await bootstrap.Open(options.Cage, workbench.ShowBootstrapProgress,
                code => { if (smoke) entryCheck.Add(code); }, lifetime.Token);
            ticketMilliseconds = watch.ElapsedMilliseconds;
            return pendingEntry.Url;
        }
        catch (Win32Exception)
        {
            throw new BootstrapException("无法启动 WSL 或 Windows 网关。请检查安装后重试。");
        }
    }

    private void ContinueWorkbenchStartup()
    {
        if (pendingEntry is not { } entry || bootstrap is not { } active) return;
        pendingEntry = null;
        if (environmentCheck is { IsCompleted: false } && environmentConnection == entry.Connection) return;
        environmentConnection = entry.Connection;
        environmentCheck = FinishWorkbench(active, entry.Connection);
    }

    private async Task FinishWorkbench(WslBootstrapper active, string connection)
    {
        environmentReady = false;
        environmentFailure = null;
        Text = "Super Cage WSL";
        try
        {
            await active.Finish(connection, stage => { if (smoke) entryCheck.Add($"stage_{stage.Number}"); }, lifetime.Token);
            if (connection == environmentConnection) environmentReady = true;
        }
        catch (OperationCanceledException) when (lifetime.IsCancellationRequested) { }
        catch (Exception error) when (error is BootstrapException or Win32Exception or IOException)
        {
            if (IsDisposed || connection != environmentConnection) return;
            environmentFailure = error is BootstrapException ? error.Message : "无法读取 Cage 后台状态，请在工作台检查。";
            Text = "Super Cage WSL · 环境待检查";
            if (tray is not null)
                tray.ShowBalloonTip(6000, "Cage 环境待检查", environmentFailure, ToolTipIcon.Warning);
        }
    }

    private int Px(int logical) => ShellWindowState.ToPixels(logical, DeviceDpi);

    private void PlaceChrome()
    {
        header.Height = Px(32);
        rail.Width = Px(19);
        expand.Bounds = new Rectangle(Px(1), Px(63), Px(17), Px(34));
        split.SplitterWidth = Math.Max(3, Px(5));
        PlaceHeader();
    }

    private void PlaceHeader()
    {
        int edge = Px(4), button = Px(26);
        collapse.Bounds = new Rectangle(header.Width - button - edge, Px(3), button, Px(26));
        refresh.Bounds = new Rectangle(collapse.Left - button, Px(3), button, Px(26));
        headerTitle.Bounds = new Rectangle(Px(11), 0, Math.Max(0, refresh.Left - Px(14)), header.Height - 1);
    }

    private void ApplyColors(ChromeStyle colors)
    {
        palette = colors;
        BackColor = rail.BackColor = colors.Paper;
        header.BackColor = headerTitle.BackColor = colors.Chrome;
        headerTitle.ForeColor = colors.Ink;
        split.Restyle(colors);
        workbench.Restyle(colors);
        dashboard.Restyle(colors);
        refresh.Restyle(colors); collapse.Restyle(colors); expand.Restyle(colors);
        header.Invalidate();
        var chrome = new WindowChrome(colors.Chrome, colors.Ink, colors.Dark);
        if (IsHandleCreated) chrome.Apply(Handle, null);
        if (tray != null) chrome.ApplyMenu(trayMenu);
    }

    internal void Reveal()
    {
        Show();
        if (WindowState == FormWindowState.Minimized) WindowState = FormWindowState.Normal;
        Activate();
        Native.SetForegroundWindow(Handle);
    }

    protected override bool ProcessCmdKey(ref Message message, Keys keys)
    {
        if (keys == SidebarShortcut) { ToggleSidebar(); return true; }
        return base.ProcessCmdKey(ref message, keys);
    }

    private void ToggleSidebar() => SetSidebar(!sidebarOpen);

    private void SetSidebar(bool visible, bool load = true)
    {
        sidebarOpen = visible;
        rail.Visible = !visible;
        split.Panel2Collapsed = !visible;
        traySidebar.Text = visible ? "隐藏 Agent指挥中心" : "显示 Agent指挥中心";
        if (visible)
        {
            ResizeSidebar();
            if (load) _ = OpenDashboard();
        }
    }

    private void ResizeSidebar()
    {
        if (adjusting || !sidebarOpen || split.Panel2Collapsed || split.ClientSize.Width < Px(8)) return;
        adjusting = true;
        try
        {
            int sidebar = ShellWindowState.SidebarPixels(width, split.ClientSize.Width, split.SplitterWidth, DeviceDpi);
            int available = split.ClientSize.Width - split.SplitterWidth;
            int left = available - sidebar;
            split.Panel1MinSize = split.Panel2MinSize = 0;
            split.SplitterDistance = left;
            split.Panel1MinSize = Math.Max(0, Math.Min(left, Px(ShellWindowState.MinimumWorkbenchWidth)));
            split.Panel2MinSize = Math.Max(0, Math.Min(sidebar, Px(ShellWindowState.MinimumSidebarWidth)));
        }
        finally { adjusting = false; }
    }

    private Task OpenDashboard(bool force = false)
    {
        if (dashboard.Ready && !force) return Task.CompletedTask;
        return dashboardOpening ??= ConnectDashboard();
    }

    private async Task ConnectDashboard()
    {
        await Task.Yield();
        try
        {
            dashboard.Loading();
            DashboardStart state = await launcher.Ensure(options.Dashboard, !smoke, lifetime.Token);
            if (IsDisposed) return;
            if (state.Ready) await dashboard.Open();
            else dashboard.ShowError(state.Error!);
        }
        catch (OperationCanceledException) when (lifetime.IsCancellationRequested) { }
        finally { dashboardOpening = null; }
    }

    protected override void OnFormClosing(FormClosingEventArgs e)
    {
        if (!smoke) Persist();
        if (!exiting && !smoke && e.CloseReason == CloseReason.UserClosing)
        {
            Hide();
            e.Cancel = true;
        }
        else lifetime.Cancel();
        base.OnFormClosing(e);
    }

    private void Persist()
    {
        var bounds = WindowState == FormWindowState.Normal ? Bounds : RestoreBounds;
        try
        {
            new ShellWindowState(new WindowPlacement(bounds.Left, bounds.Top, bounds.Width, bounds.Height, DeviceDpi,
                WindowState == FormWindowState.Maximized), sidebarOpen, width).Write(statePath);
        }
        catch (Exception error) when (error is IOException or UnauthorizedAccessException) { }
    }

    protected override void Dispose(bool disposing)
    {
        if (disposing)
        {
            tray?.Dispose();
            trayMenu.Dispose();
            tips.Dispose();
            lifetime.Dispose();
        }
        base.Dispose(disposing);
        if (disposing) headerFont.Dispose();
    }

    private async Task RunSmoke()
    {
        string? expandedPath = null, collapsedPath = null, fault = null;
        bool expanded = false, collapsed = false, reopened = false, applied = false;
        int sessionStatus = 0;
        object Details(BrowserPane pane) => new
        {
            loaded = pane.Ready && pane.OriginMatched, pane.Title, pane.Failure, pane.ScriptErrors, pane.ProcessFailures
        };
        object cage = Details(workbench), bridge = Details(dashboard);
        bool[] released = [false, false];
        try
        {
            using var ceiling = new CancellationTokenSource(TimeSpan.FromSeconds(36));
            await Task.WhenAll(workbench.Open(), OpenDashboard()).WaitAsync(ceiling.Token);
            while (!(workbench.Ready && dashboard.Ready && appearanceSamples > 0)
                && workbench.Failure is null && dashboard.Failure is null)
                await Task.Delay(100, ceiling.Token);
            await Task.Delay(350, ceiling.Token);
            for (int attempt = 0; attempt < 15 && sessionStatus != 200 && workbench.Ready; attempt++)
            {
                sessionStatus = await workbench.WorkbenchSessionStatus().WaitAsync(ceiling.Token);
                if (sessionStatus != 200) await Task.Delay(150, ceiling.Token);
            }
            if (environmentCheck != null) await environmentCheck.WaitAsync(ceiling.Token);
            applied = appearanceSamples > 0 && Native.ConfirmCaption(Handle, palette.Chrome);
            expanded = !split.Panel2Collapsed && !rail.Visible && split.Panel2.Width >= Px(ShellWindowState.MinimumSidebarWidth);
            if (workbench.Ready && dashboard.Ready)
            {
                TopMost = true;
                Reveal();
                await Task.Delay(250, ceiling.Token);
                expandedPath = options.Screenshot ?? Path.ChangeExtension(options.SmokeOutput!, ".png");
                await CaptureWindow(expandedPath).WaitAsync(ceiling.Token);
            }
            collapse.PerformClick();
            await Task.Delay(220, ceiling.Token);
            collapsed = split.Panel2Collapsed && rail.Visible;
            if (expandedPath != null)
            {
                collapsedPath = Path.Combine(Path.GetDirectoryName(expandedPath)!,
                    Path.GetFileNameWithoutExtension(expandedPath) + "-collapsed.png");
                await CaptureWindow(collapsedPath).WaitAsync(ceiling.Token);
            }
            expand.PerformClick();
            await Task.Delay(250, ceiling.Token);
            reopened = !split.Panel2Collapsed && !rail.Visible && split.Panel2.Width >= Px(ShellWindowState.MinimumSidebarWidth);
        }
        catch (Exception error) when (error is OperationCanceledException or IOException or UnauthorizedAccessException
            or System.ComponentModel.Win32Exception or InvalidOperationException
            or System.Runtime.InteropServices.ExternalException)
        {
            fault = error.GetType().Name;
        }
        finally
        {
            cage = Details(workbench);
            bridge = Details(dashboard);
            bool valid = fault == null && workbench.Ready && workbench.OriginMatched && dashboard.Ready && dashboard.OriginMatched
                && workbench.Title.Contains("Super Cage", StringComparison.OrdinalIgnoreCase)
                && dashboard.Title.Contains("Agent指挥中心", StringComparison.Ordinal)
                && workbench.ScriptErrors + dashboard.ScriptErrors + workbench.ProcessFailures + dashboard.ProcessFailures == 0
                && sessionStatus == 200 && applied && expanded && collapsed && reopened && expandedPath != null && collapsedPath != null
                && (!WslBootstrapper.AppliesTo(options.Cage) || (environmentReady && workbench.TicketProvided && workbench.SessionExchangeHttp == 200));
            try
            {
                released = await Task.WhenAll(workbench.CloseBrowser(), dashboard.CloseBrowser());
                SmokePassed = valid && released.All(value => value);
                var result = new
                {
                    ok = SmokePassed, cage, workbenchSessionHttp = sessionStatus, workbench.TicketProvided, workbench.SessionExchangeHttp, entryCheck,
                    ticketMilliseconds, environmentReady, environmentFailure,
                    dashboard = bridge, appearanceSamples, applied, dark = palette.Dark,
                    chrome = $"#{palette.Chrome.R:X2}{palette.Chrome.G:X2}{palette.Chrome.B:X2}",
                    sidebar = new { expanded, collapsed, reopened, width = ShellWindowState.ToLogical(split.Panel2.Width, DeviceDpi) },
                    separateProfiles = workbench.Profile != dashboard.Profile, browserProcessesReleased = released,
                    screenshots = new { expanded = expandedPath, collapsed = collapsedPath }, fault
                };
                Directory.CreateDirectory(Path.GetDirectoryName(options.SmokeOutput!)!);
                File.WriteAllText(options.SmokeOutput!, JsonSerializer.Serialize(result,
                    new JsonSerializerOptions { WriteIndented = true }));
            }
            finally { exiting = true; Close(); }
        }
    }

    private async Task CaptureWindow(string path)
    {
        Rectangle bounds = Native.WindowBounds(Handle, Bounds);
        using var capture = new Bitmap(bounds.Width, bounds.Height, PixelFormat.Format24bppRgb);
        using var graphics = Graphics.FromImage(capture);
        var dc = graphics.GetHdc();
        try
        {
            if (!Native.PrintWindow(Handle, dc, 2)) throw new InvalidOperationException("Window capture failed.");
        }
        finally { graphics.ReleaseHdc(dc); }
        // HWND capture supplies the frame and chrome. Each browser supplies its own real viewport.
        await workbench.PaintPreview(graphics, bounds.Location);
        await dashboard.PaintPreview(graphics, bounds.Location);
        Directory.CreateDirectory(Path.GetDirectoryName(path)!);
        Rectangle frame = Rectangle.Intersect(bounds, Native.Frame(Handle, bounds));
        frame.Offset(-bounds.Left, -bounds.Top);
        using var trimmed = capture.Clone(frame, PixelFormat.Format24bppRgb);
        using var output = new FileStream(path, FileMode.Create, FileAccess.Write);
        trimmed.Save(output, ImageFormat.Png);
    }

    private static class Native
    {
        [DllImport("user32.dll")]
        [return: MarshalAs(UnmanagedType.Bool)]
        internal static extern bool SetForegroundWindow(IntPtr window);

        [DllImport("user32.dll")]
        [return: MarshalAs(UnmanagedType.Bool)]
        internal static extern bool PrintWindow(IntPtr window, IntPtr dc, uint flags);

        [DllImport("user32.dll")]
        [return: MarshalAs(UnmanagedType.Bool)]
        private static extern bool GetWindowRect(IntPtr window, out Rect frame);

        [DllImport("dwmapi.dll", EntryPoint = "DwmGetWindowAttribute")]
        private static extern int Attribute(IntPtr window, int attribute, out int data, int size);

        [DllImport("dwmapi.dll")]
        private static extern int DwmSetWindowAttribute(IntPtr window, int attribute, ref int data, int size);

        [DllImport("dwmapi.dll", EntryPoint = "DwmGetWindowAttribute")]
        private static extern int WindowFrame(IntPtr window, int attribute, out Rect data, int size);

        [StructLayout(LayoutKind.Sequential)]
        private struct Rect { public int Left, Top, Right, Bottom; }

        internal static bool ConfirmCaption(IntPtr window, Color expected)
        {
            if (SystemInformation.HighContrast || !OperatingSystem.IsWindowsVersionAtLeast(10, 0, 22000)) return true;
            int color = ColorTranslator.ToWin32(expected);
            if (Attribute(window, 35, out int reported, sizeof(int)) == 0 && reported == color) return true;
            return DwmSetWindowAttribute(window, 35, ref color, sizeof(int)) == 0;
        }

        internal static Rectangle WindowBounds(IntPtr window, Rectangle fallback) =>
            GetWindowRect(window, out var box) && box.Right > box.Left && box.Bottom > box.Top
                ? Rectangle.FromLTRB(box.Left, box.Top, box.Right, box.Bottom) : fallback;

        internal static Rectangle Frame(IntPtr window, Rectangle fallback) =>
            WindowFrame(window, 9, out var box, Marshal.SizeOf<Rect>()) == 0 && box.Right > box.Left && box.Bottom > box.Top
                ? Rectangle.FromLTRB(box.Left, box.Top, box.Right, box.Bottom) : fallback;
    }
}
