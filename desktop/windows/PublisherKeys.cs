namespace Cage.Windows;

// SHA-256 of the public keys (SubjectPublicKeyInfo, DER) that sign published
// Windows packages. The certificate is self-signed, so Windows does not trust
// it; Authenticode accepts it for these keys alone. The private key stays off
// GitHub (docs/releasing.md). To replace a key, publish one version signed with
// the old key that lists both.
internal static class PublisherKeys
{
    public static readonly string[] Pinned = [
        "E3CCCCC2A5A0ECFAFE305B6B1D505746FC789928EF5E9A3E11326FB3574217D9",
    ];
}
