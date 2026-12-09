using System.Text.Json;

namespace Cage.Wsl;

internal static class WslEntry
{
    internal static string? SingleJsonReply(string stdout)
    {
        // Go's encoder emits one compact JSON object. Ignore console notices
        // outside that record, and reject ambiguous output.
        string[] rows = stdout.Split('\n').Select(line => line.Trim().TrimStart('\uFEFF'))
            .Where(line => line.StartsWith('{') && line.EndsWith('}')).Take(2).ToArray();
        return rows.Length == 1 ? rows[0] : null;
    }

    internal static Uri? FromGatewayReply(Uri address, string json)
    {
        try
        {
            using var parsed = JsonDocument.Parse(json);
            var reply = parsed.RootElement;
            string? value = reply.Str("url");
            if (!WslOptions.TryWebUrl(value, out Uri? entry) || entry!.AbsolutePath != "/"
                || entry.Fragment.Length != 65 || !HasTicket(entry.Fragment[1..])) return null;
            if (WslOptions.InOrigin(address, value)) return entry;

            // The authenticated desktop CLI can report a fallback port for the default launcher.
            // Explicit URLs keep their configured origin, and legacy recovery keeps its existing rules.
            var controller = reply.Field("controller");
            return WslBootstrapper.AppliesTo(address) && entry.Scheme == "http" && entry.Host == address.Host
                && entry.Port >= 1024 && reply.Str("status") == "ready"
                && controller.Field("protocol") is { ValueKind: JsonValueKind.Number } protocol
                && protocol.TryGetInt32(out int version) && version > 0
                && controller.Field("pid") is { ValueKind: JsonValueKind.Number } pid
                && pid.TryGetInt32(out int processId) && processId > 1 ? entry : null;
        }
        catch (JsonException) { return null; }
    }

    private static bool HasTicket(string? value) => value is { Length: 64 } && value.All(Uri.IsHexDigit);
}
