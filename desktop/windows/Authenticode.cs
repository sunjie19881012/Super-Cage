using System.Runtime.InteropServices;
using System.Security.Cryptography;
using System.Security.Cryptography.X509Certificates;

namespace Cage.Windows;

internal static class Authenticode
{
    private static readonly Lazy<(string Key, string Organization)> Own = new(() => Identity(Environment.ProcessPath!));

    public static string Publisher(string path) => Identity(path).Key;

    private const int UntrustedRoot = unchecked((int)0x800B0109); // CERT_E_UNTRUSTEDROOT

    // Key identifies one certificate. Organization is the publisher Windows
    // verified in the subject, which stays the same when a certificate is
    // renewed with a new key. A pinned self-signed certificate has a key alone:
    // anyone can write any organization into such a certificate.
    private static (string Key, string Organization) Identity(string path)
    {
        UpdatePolicy.PlainPath(path);
        var file = new TrustFile { Size = (uint)Marshal.SizeOf<TrustFile>(), Path = path };
        var memory = Marshal.AllocHGlobal(Marshal.SizeOf<TrustFile>());
        try
        {
            Marshal.StructureToPtr(file, memory, false);
            var data = new TrustData {
                Size = (uint)Marshal.SizeOf<TrustData>(), UiChoice = 2, UnionChoice = 1,
                File = memory, StateAction = 1,
                // Verification must not make a direct network request around the
                // selected Cage proxy. Windows uses its existing trust cache.
                ProviderFlags = 0x1000,
            };
            var action = new Guid("00AAC56B-CD44-11D0-8CC2-00C04FC295EE");
            X509Certificate2 certificate;
            int result;
            try
            {
                // Windows reports a changed file, a missing signature and a
                // broken signature before it reports an untrusted root, so this
                // one result means the signature itself is intact.
                result = WinVerifyTrust(new IntPtr(-1), ref action, ref data);
                if (result is not (0 or UntrustedRoot)) throw new IOException(Unverified);
                certificate = Signer(data.StateData);
            }
            finally { data.StateAction = 2; _ = WinVerifyTrust(new IntPtr(-1), ref action, ref data); }
            using (certificate)
            {
                var key = Convert.ToHexString(SHA256.HashData(certificate.PublicKey.ExportSubjectPublicKeyInfo()));
                if (result == 0) return (key, UpdatePolicy.PublisherOrganization(certificate.SubjectName));
                if (!PublisherKeys.Pinned.Contains(key, StringComparer.Ordinal)) throw new IOException(Unverified);
                return (key, "");
            }
        }
        finally { Marshal.DestroyStructure<TrustFile>(memory); Marshal.FreeHGlobal(memory); }
    }

    private const string Unverified = "Windows 无法验证安装包签名；原应用已保留。请确认系统证书信任状态。";

    // The certificate whose signature this verification checked, not one read
    // from the file a second time.
    private static X509Certificate2 Signer(IntPtr state)
    {
        var provider = WTHelperProvDataFromStateData(state);
        var signer = provider == IntPtr.Zero ? IntPtr.Zero : WTHelperGetProvSignerFromChain(provider, 0, false, 0);
        var entry = signer == IntPtr.Zero ? IntPtr.Zero : WTHelperGetProvCertFromChain(signer, 0);
        // CRYPT_PROVIDER_CERT: a size, then the certificate context.
        var context = entry == IntPtr.Zero ? IntPtr.Zero : Marshal.ReadIntPtr(entry, IntPtr.Size);
        return context == IntPtr.Zero ? throw new IOException(Unverified) : new X509Certificate2(context);
    }

    // Why this installation cannot be updated in place, or null when it can.
    // Asked before a download, which is large and would fail at the very end.
    public static string? UpdateUnavailable()
    {
        if (!OperatingSystem.IsWindows()) return null;
        try { _ = Own.Value; return null; }
        catch (IOException) { return "当前安装的 Super Cage 没有发布者签名，不能在应用内更新。请从发布页面下载安装包，手动安装一次。"; }
        catch (InvalidDataException error) { return error.Message + "，不能在应用内更新。请从发布页面下载安装包，手动安装。"; }
    }

    // A file matches when it carries the expected certificate key, or when the
    // running App carries that key and either lists both keys as its publisher's
    // or Windows trusts the file's signature for the same verified organization.
    // The last two keep updates working after the signing key or certificate is
    // replaced.
    public static void SamePublisher(string path, string expected)
    {
        var actual = Identity(path);
        if (string.Equals(actual.Key, expected, StringComparison.Ordinal)) return;
        var own = Own.Value;
        if (string.Equals(own.Key, expected, StringComparison.Ordinal))
        {
            if (PublisherKeys.Pinned.Contains(own.Key, StringComparer.Ordinal) && PublisherKeys.Pinned.Contains(actual.Key, StringComparer.Ordinal)) return;
            if (own.Organization.Length != 0 && string.Equals(actual.Organization, own.Organization, StringComparison.Ordinal)) return;
        }
        throw new IOException("更新包的发布者签名与当前 Super Cage 不一致");
    }

    [StructLayout(LayoutKind.Sequential, CharSet = CharSet.Unicode)]
    private struct TrustFile { public uint Size; [MarshalAs(UnmanagedType.LPWStr)] public string Path; public IntPtr Handle; public IntPtr KnownSubject; }
    [StructLayout(LayoutKind.Sequential)]
    private struct TrustData {
        public uint Size; public IntPtr PolicyCallback, SipClient;
        public uint UiChoice, RevocationChecks, UnionChoice; public IntPtr File;
        public uint StateAction; public IntPtr StateData, UrlReference;
        public uint ProviderFlags, UiContext; public IntPtr SignatureSettings;
    }
    [DllImport("wintrust.dll", ExactSpelling = true, PreserveSig = true)]
    private static extern int WinVerifyTrust(IntPtr window, ref Guid action, ref TrustData data);
    [DllImport("wintrust.dll", ExactSpelling = true)]
    private static extern IntPtr WTHelperProvDataFromStateData(IntPtr state);
    [DllImport("wintrust.dll", ExactSpelling = true)]
    private static extern IntPtr WTHelperGetProvSignerFromChain(IntPtr provider, uint signer, [MarshalAs(UnmanagedType.Bool)] bool counterSigner, uint counterSignerIndex);
    [DllImport("wintrust.dll", ExactSpelling = true)]
    private static extern IntPtr WTHelperGetProvCertFromChain(IntPtr signer, uint certificate);
}
