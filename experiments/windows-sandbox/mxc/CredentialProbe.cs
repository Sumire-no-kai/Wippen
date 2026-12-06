using System.Runtime.InteropServices;
using System.Text.Json;
using System.Text.RegularExpressions;

static class CredentialProbe
{
    [DllImport("advapi32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    [return: MarshalAs(UnmanagedType.Bool)]
    private static extern bool CredRead(string target, uint type, uint flags, out IntPtr credential);

    [DllImport("advapi32.dll")]
    private static extern void CredFree(IntPtr credential);

    public static int Run(string[] args)
    {
        if (args.Length != 3 || !Regex.IsMatch(args[1], @"\AWippen\.Pilot\.[a-f0-9]{32}\z"))
            return 2;

        // Only report whether the randomly named synthetic entry was accessible.
        var readable = CredRead(args[1], 1, 0, out var entry);
        var winerror = readable ? 0 : Marshal.GetLastWin32Error();
        if (readable)
            CredFree(entry);
        File.WriteAllText(args[2], JsonSerializer.Serialize(new { readable, winerror }));
        return 0;
    }
}
