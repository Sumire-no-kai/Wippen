using System.Runtime.InteropServices;
using System.Text.Json;
using System.Text.Json.Serialization;
using Microsoft.Mxc.Sdk.V1;

if (!OperatingSystem.IsWindows() ||
    Environment.GetEnvironmentVariable("GITHUB_ACTIONS") != "true" ||
    Environment.GetEnvironmentVariable("RUNNER_ENVIRONMENT") != "github-hosted")
{
    Console.Error.WriteLine("Run this experiment only on a GitHub-hosted Windows runner.");
    return 1;
}

// This queries the SDK's ProcessContainer capabilities without starting a
// workload, performing host preparation or changing firewall rules.
try
{
    var probe = MxcContainer.Probe();
    var options = new JsonSerializerOptions();
    options.Converters.Add(new JsonStringEnumConverter());
    Console.WriteLine(JsonSerializer.Serialize(new
    {
        processArchitecture = RuntimeInformation.ProcessArchitecture,
        osArchitecture = RuntimeInformation.OSArchitecture,
        probe,
    }, options));
    return 0;
}
catch (MxcException error)
{
    Console.WriteLine(JsonSerializer.Serialize(new
    {
        error = error.Message,
        remediation = error.Remediation,
    }));
    return 0;
}
