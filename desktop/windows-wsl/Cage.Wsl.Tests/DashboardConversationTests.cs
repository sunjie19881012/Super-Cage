using Microsoft.VisualStudio.TestTools.UnitTesting;

namespace Cage.Wsl.Tests;

[TestClass]
public class DashboardConversationTests
{
    [TestMethod]
    public void AcceptsAConversationUuidOrAnExplicitClear()
    {
        Assert.IsTrue(BrowserPane.TryReadConversation(
            """{"kind":"cage-wsl-conversation","sessionId":"FE161328-67E8-4E3D-9500-CFE7CFE8A477"}""", out var id));
        Assert.AreEqual("fe161328-67e8-4e3d-9500-cfe7cfe8a477", id);
        Assert.IsTrue(BrowserPane.TryReadConversation("""{"kind":"cage-wsl-conversation","sessionId":null}""", out id));
        Assert.IsNull(id);
    }

    [DataTestMethod]
    [DataRow("{}")]
    [DataRow("{\"kind\":\"cage-wsl-appearance\",\"sessionId\":null}")]
    [DataRow("{\"kind\":\"cage-wsl-conversation\"}")]
    [DataRow("{\"kind\":\"cage-wsl-conversation\",\"sessionId\":{}}")]
    [DataRow("{\"kind\":\"cage-wsl-conversation\",\"sessionId\":\"231e52f40454ccdb\"}")]
    public void IgnoresUnrelatedOrInvalidMessages(string json)
    {
        Assert.IsFalse(BrowserPane.TryReadConversation(json, out var id));
        Assert.IsNull(id);
    }
}
