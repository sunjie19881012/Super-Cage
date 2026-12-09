using System.ComponentModel;
using System.Drawing.Drawing2D;
using System.Text.Json;
using Microsoft.Win32;

namespace Cage.Wsl;

internal sealed record ChromeStyle(Color Chrome, Color Paper, Color Line, Color Ink, Color Accent, bool Dark)
{
    internal Color Card => Dark ? Color.FromArgb(42, 41, 38) : Color.White;
    internal Color Button => Dark ? Color.FromArgb(243, 241, 234) : Color.FromArgb(31, 30, 29);
    internal Color Hover => Blend(Chrome, Ink, 0.07);
    internal Color Muted => Blend(Ink, Paper, 0.25);

    internal static ChromeStyle Initial() => Defaults(
        Registry.GetValue(@"HKEY_CURRENT_USER\Software\Microsoft\Windows\CurrentVersion\Themes\Personalize",
            "AppsUseLightTheme", 1) is 0);

    internal static ChromeStyle Defaults(bool dark) => dark
        ? new(Html("#1a1918"), Html("#1f1e1d"), Html("#34322e"), Html("#f3f1ea"), Html("#e8936f"), true)
        : new(Html("#f3f1ea"), Html("#faf9f5"), Html("#e5e2d9"), Html("#1f1e1d"), Html("#c56c4c"), false);

    private static Color Html(string value) => ColorTranslator.FromHtml(value);

    internal static ChromeStyle? FromWebMessage(string json)
    {
        if (json.Length > 2048) return null;
        try
        {
            using var data = JsonDocument.Parse(json);
            var value = data.RootElement;
            if (value.ValueKind != JsonValueKind.Object || !value.TryGetProperty("kind", out var kind)
                || kind.ValueKind != JsonValueKind.String || kind.GetString() != "cage-wsl-appearance") return null;
            Color? chrome = Read("chrome");
            Color? paper = Read("paper");
            bool dark = (paper ?? chrome) is Color surface ? surface.GetBrightness() < 0.5
                : value.TryGetProperty("dark", out var mode) && mode.ValueKind == JsonValueKind.True;
            ChromeStyle fallback = Defaults(dark);
            return new(chrome ?? fallback.Chrome, paper ?? fallback.Paper, Read("line") ?? fallback.Line,
                Read("ink") ?? fallback.Ink, Read("accent") ?? fallback.Accent, dark);

            Color? Read(string key)
            {
                if (!value.TryGetProperty(key, out var color) || color.ValueKind != JsonValueKind.String) return null;
                string? text = color.GetString();
                return text is { Length: 7 } && text[0] == '#' && text.AsSpan(1).ToString().All(Uri.IsHexDigit)
                    ? Html(text) : null;
            }
        }
        catch (JsonException) { return null; }
    }

    internal static Color Blend(Color start, Color end, double amount) => Color.FromArgb(
        (int)Math.Round(start.R + (end.R - start.R) * amount),
        (int)Math.Round(start.G + (end.G - start.G) * amount),
        (int)Math.Round(start.B + (end.B - start.B) * amount));

    internal static string AppearanceScript(Uri url)
    {
        // This script reports colours only, and runs in the left top-level document.
        string authority = JsonSerializer.Serialize(url.GetLeftPart(UriPartial.Authority));
        return $$"""
            (() => {
              if (window !== window.top || location.origin !== {{authority}}) return;
              const media = matchMedia('(prefers-color-scheme: dark)');
              const keys = ['chrome', 'paper', 'line', 'ink', 'accent'];
              const ctx = document.createElement('canvas').getContext('2d');
              let previous = '', pending = false;
              function report() {
                pending = false;
                if (!document.documentElement) return;
                const style = getComputedStyle(document.documentElement);
                const colors = { kind: 'cage-wsl-appearance', dark: media.matches };
                for (const key of keys) {
                  const color = style.getPropertyValue('--' + key).trim();
                  if (!color || !ctx || !CSS.supports('color', color)) continue;
                  ctx.fillStyle = color;
                  if (/^#[a-f\d]{6}$/i.test(ctx.fillStyle)) colors[key] = ctx.fillStyle;
                }
                const message = JSON.stringify(colors);
                if (message === previous) return;
                previous = message;
                window.chrome.webview.postMessage(colors);
              }
              function schedule() {
                if (!pending) { pending = true; requestAnimationFrame(report); }
              }
              function start() {
                const observer = new MutationObserver(schedule);
                observer.observe(document.documentElement, { attributes: true, attributeFilter: ['class', 'style', 'data-theme'] });
                if (document.body) observer.observe(document.body, { attributes: true, attributeFilter: ['class', 'style', 'data-theme'] });
                if (document.head) observer.observe(document.head, { childList: true, subtree: true });
                media.addEventListener('change', schedule);
                schedule();
              }
              if (document.readyState === 'loading') addEventListener('DOMContentLoaded', start, { once: true });
              else start();
              addEventListener('load', schedule, { once: true });
            })();
            """;
    }
}

internal sealed class HairlineSplit : SplitContainer
{
    private readonly System.Windows.Forms.Timer fade = new() { Interval = 16 };
    private ChromeStyle style = ChromeStyle.Initial();
    private float emphasis;
    private bool hovered;
    private bool dragging;

    internal HairlineSplit()
    {
        BorderStyle = BorderStyle.None;
        FixedPanel = FixedPanel.Panel2;
        Panel1MinSize = Panel2MinSize = 0;
        SplitterWidth = 5;
        fade.Tick += (_, _) =>
        {
            float goal = dragging ? 0.75f : hovered ? 0.48f : 0;
            emphasis += Math.Clamp(goal - emphasis, -0.085f, 0.085f);
            Invalidate(SplitterRectangle);
            if (Math.Abs(goal - emphasis) < 0.001f) fade.Stop();
        };
    }

    internal void Restyle(ChromeStyle next)
    {
        style = next;
        BackColor = Panel1.BackColor = Panel2.BackColor = next.Paper;
        Invalidate(SplitterRectangle);
    }

    protected override void OnPaint(PaintEventArgs e)
    {
        base.OnPaint(e);
        if (Panel2Collapsed) return;
        Rectangle track = SplitterRectangle;
        using var paper = new SolidBrush(style.Paper);
        using var line = new SolidBrush(ChromeStyle.Blend(style.Line, style.Accent, emphasis));
        e.Graphics.FillRectangle(paper, track);
        e.Graphics.FillRectangle(line, track.Left + track.Width / 2, track.Top, 1, track.Height);
    }

    protected override void OnMouseMove(MouseEventArgs e)
    {
        base.OnMouseMove(e);
        bool inside = SplitterRectangle.Contains(e.Location);
        if (hovered == inside) return;
        hovered = inside;
        fade.Start();
    }

    protected override void OnMouseLeave(EventArgs e) { base.OnMouseLeave(e); hovered = false; fade.Start(); }
    protected override void OnMouseDown(MouseEventArgs e)
    {
        dragging = e.Button == MouseButtons.Left && SplitterRectangle.Contains(e.Location);
        fade.Start();
        base.OnMouseDown(e);
    }
    protected override void OnMouseUp(MouseEventArgs e) { base.OnMouseUp(e); dragging = false; fade.Start(); }
    protected override void Dispose(bool disposing) { if (disposing) fade.Dispose(); base.Dispose(disposing); }
}

internal enum ShellIcon { None, Refresh, Collapse, Expand }

internal sealed class ChromeButton : Button
{
    private ChromeStyle style = ChromeStyle.Initial();
    private bool hovered;
    [DesignerSerializationVisibility(DesignerSerializationVisibility.Hidden)]
    internal ShellIcon Symbol { get; init; }
    [DesignerSerializationVisibility(DesignerSerializationVisibility.Hidden)]
    internal bool Primary { get; init; }
    [DesignerSerializationVisibility(DesignerSerializationVisibility.Hidden)]
    internal bool Outline { get; init; }

    internal ChromeButton()
    {
        SetStyle(ControlStyles.UserPaint | ControlStyles.OptimizedDoubleBuffer | ControlStyles.AllPaintingInWmPaint, true);
        FlatStyle = FlatStyle.Flat;
        FlatAppearance.BorderSize = 0;
        Cursor = Cursors.Hand;
        AccessibleRole = AccessibleRole.PushButton;
    }

    internal void Restyle(ChromeStyle next) { style = next; Invalidate(); }

    protected override void OnMouseEnter(EventArgs e) { base.OnMouseEnter(e); hovered = true; Invalidate(); }
    protected override void OnMouseLeave(EventArgs e) { base.OnMouseLeave(e); hovered = false; Invalidate(); }
    protected override void OnGotFocus(EventArgs e) { base.OnGotFocus(e); Invalidate(); }
    protected override void OnLostFocus(EventArgs e) { base.OnLostFocus(e); Invalidate(); }

    protected override void OnPaint(PaintEventArgs e)
    {
        var g = e.Graphics;
        g.Clear(Primary ? style.Card : Parent?.BackColor ?? style.Chrome);
        g.SmoothingMode = SmoothingMode.AntiAlias;
        var rounded = new Rectangle(1, 1, Math.Max(1, Width - 2), Math.Max(1, Height - 2));
        Color fill = Primary ? (hovered ? ChromeStyle.Blend(style.Button, style.Accent, 0.14) : style.Button)
            : hovered ? style.Hover : style.Chrome;
        Color ink = Primary ? (style.Dark ? Color.FromArgb(31, 30, 29) : Color.White) : style.Ink;
        using var brush = new SolidBrush(fill);
        g.FillRoundedRectangle(brush, rounded, new Size(7, 7));
        if (Outline || Focused)
        {
            using var border = new Pen(Focused ? style.Accent : style.Line);
            g.DrawRoundedRectangle(border, rounded, new Size(7, 7));
        }
        if (Symbol == ShellIcon.None)
        {
            TextRenderer.DrawText(g, Text, Font, ClientRectangle, ink,
                TextFormatFlags.HorizontalCenter | TextFormatFlags.VerticalCenter | TextFormatFlags.NoPadding);
            return;
        }
        using var pen = new Pen(ink, Math.Max(1.25f, DeviceDpi / 96f)) { StartCap = LineCap.Round, EndCap = LineCap.Round };
        float x = Width / 2f, y = Height / 2f, size = 5f * DeviceDpi / 96f;
        if (Symbol == ShellIcon.Refresh)
        {
            g.DrawArc(pen, x - size, y - size, size * 2, size * 2, -48, 296);
            PointF[] arrow = [new(x + size, y - size), new(x + size, y - size * .22f), new(x + size * .22f, y - size * .22f)];
            g.DrawLines(pen, arrow);
        }
        else
        {
            int direction = Symbol == ShellIcon.Expand ? -1 : 1;
            PointF[] chevron = [new(x - size * .45f * direction, y - size * .65f), new(x + size * .32f * direction, y),
                new(x - size * .45f * direction, y + size * .65f)];
            g.DrawLines(pen, chevron);
        }
    }
}
