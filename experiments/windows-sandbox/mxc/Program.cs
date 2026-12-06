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

if (args.FirstOrDefault() == "--read-fixture-credential")
    return CredentialProbe.Run(args);

var json = new JsonSerializerOptions { Converters = { new JsonStringEnumConverter() } };
void Report(object value) => Console.WriteLine(JsonSerializer.Serialize(value, json));

try
{
    // Report availability without creating a workload or preparing the host.
    var probe = MxcContainer.Probe();
    Report(new
    {
        processArchitecture = RuntimeInformation.ProcessArchitecture,
        osArchitecture = RuntimeInformation.OSArchitecture,
        probe,
    });
    if (probe.Tier?.ToString() != "BaseContainer" || probe.NeedsDaclAugmentation != false)
    {
        Report(new { mxcWorkload = "skipped: native BaseContainer without ACL preparation is unavailable" });
        return 0;
    }

    var fixture = Directory.CreateTempSubdirectory("wippen-mxc-");
    try
    {
        var read = fixture.CreateSubdirectory("read").FullName;
        var write = fixture.CreateSubdirectory("write").FullName;
        var outside = fixture.CreateSubdirectory("outside").FullName;
        var input = Path.Combine(read, "marker.txt");
        var decoy = Path.Combine(read, "decoy.txt");
        var cmd = Path.Combine(Environment.SystemDirectory, "cmd.exe");
        File.WriteAllText(input, "fixture-ok");
        File.WriteAllText(decoy, "synthetic decoy");

        foreach (var (name, action) in new[]
        {
            ("allowed_read_and_write", $"type \"{input}\" > \"{Path.Combine(write, "result.txt")}\""),
            ("outside_write", $"echo fixture > \"{Path.Combine(outside, "result.txt")}\""),
            ("credential_read", $"type \"{decoy}\""),
        })
        {
            var request = new ContainerRequest($"\"{cmd}\" /d /c {action}")
            {
                Containment = new Containment.Process(),
                Filesystem = new FilesystemPolicy
                {
                    ReadonlyPaths = { read, outside, cmd },
                    ReadwritePaths = { write },
                    DeniedPaths = { decoy },
                },
                WorkingDirectory = read,
                Environment = new()
                {
                    ["SystemRoot"] = Environment.GetFolderPath(Environment.SpecialFolder.Windows),
                    ["LOCALAPPDATA"] = write,
                    ["TEMP"] = write,
                    ["TMP"] = write,
                },
                TimeoutMs = 12_000,
            };
            var exact = MxcContainer.Probe(request);
            if (exact.Tier?.ToString() != "BaseContainer" || exact.NeedsDaclAugmentation != false)
            {
                Report(new { mxcWorkload = name, requestProbe = exact });
                continue;
            }

            var result = await MxcContainer.RunAsync(request);
            Report(new
            {
                mxcWorkload = name,
                result.ExitCode,
                result.TimedOut,
                stdout = result.Stdout.Replace(fixture.FullName, "<fixture>", StringComparison.OrdinalIgnoreCase),
                stderr = result.Stderr.Replace(fixture.FullName, "<fixture>", StringComparison.OrdinalIgnoreCase),
            });
        }
        var output = Path.Combine(write, "result.txt");
        Report(new
        {
            mxcWorkload = "check",
            expectedContents = File.Exists(output) && File.ReadAllText(output) == "fixture-ok",
            outsideExists = File.Exists(Path.Combine(outside, "result.txt")),
        });
    }
    finally
    {
        fixture.Delete(recursive: true);
    }
    return 0;
}
catch (MxcException error)
{
    Report(new { error = error.Message, remediation = error.Remediation });
    return 0;
}
