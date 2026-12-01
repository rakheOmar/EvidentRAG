if (-not ("EvidentDevJob" -as [type])) {
    Add-Type -TypeDefinition @'
using System;
using System.ComponentModel;
using System.Runtime.InteropServices;
using Microsoft.Win32.SafeHandles;

public static class EvidentDevJob {
    [StructLayout(LayoutKind.Sequential)]
    struct BasicLimits {
        public long PerProcessUserTimeLimit, PerJobUserTimeLimit;
        public uint LimitFlags;
        public UIntPtr MinimumWorkingSetSize, MaximumWorkingSetSize;
        public uint ActiveProcessLimit;
        public UIntPtr Affinity;
        public uint PriorityClass, SchedulingClass;
    }
    [StructLayout(LayoutKind.Sequential)]
    struct IoCounters {
        public ulong ReadOperationCount, WriteOperationCount, OtherOperationCount;
        public ulong ReadTransferCount, WriteTransferCount, OtherTransferCount;
    }
    [StructLayout(LayoutKind.Sequential)]
    struct ExtendedLimits {
        public BasicLimits BasicLimitInformation;
        public IoCounters IoInfo;
        public UIntPtr ProcessMemoryLimit, JobMemoryLimit, PeakProcessMemoryUsed, PeakJobMemoryUsed;
    }
    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    static extern SafeFileHandle CreateJobObject(IntPtr attributes, string name);
    [DllImport("kernel32.dll", SetLastError = true)]
    static extern bool SetInformationJobObject(SafeFileHandle job, int infoClass, IntPtr info, uint length);
    [DllImport("kernel32.dll", SetLastError = true)]
    static extern bool AssignProcessToJobObject(SafeFileHandle job, IntPtr process);

    public static SafeFileHandle Create() {
        var job = CreateJobObject(IntPtr.Zero, null);
        if (job.IsInvalid) throw new Win32Exception(Marshal.GetLastWin32Error());
        var limits = new ExtendedLimits();
        limits.BasicLimitInformation.LimitFlags = 0x2000; // KILL_ON_JOB_CLOSE
        int size = Marshal.SizeOf<ExtendedLimits>();
        IntPtr buffer = Marshal.AllocHGlobal(size);
        try {
            Marshal.StructureToPtr(limits, buffer, false);
            if (!SetInformationJobObject(job, 9, buffer, (uint)size))
                throw new Win32Exception(Marshal.GetLastWin32Error());
            return job;
        } catch {
            job.Dispose();
            throw;
        } finally {
            Marshal.FreeHGlobal(buffer);
        }
    }
    public static void Assign(SafeFileHandle job, IntPtr process) {
        if (!AssignProcessToJobObject(job, process))
            throw new Win32Exception(Marshal.GetLastWin32Error());
    }
}
'@
}

function New-DevJob {
    return [EvidentDevJob]::Create()
}

function Close-DevJob($job) {
    if ($null -ne $job) { $job.Dispose() }
}

function Start-DevJobProcess($job, $directory, $executable, $arguments, $output, $errorFile) {
    # The gate prevents the wrapper from spawning any descendants before it is
    # assigned to the job. Descendants then inherit membership automatically.
    $name = "Local\EvidentDev-" + [guid]::NewGuid().ToString("N")
    $gate = [Threading.EventWaitHandle]::new($false, [Threading.EventResetMode]::ManualReset, $name)
    $ready = [Threading.EventWaitHandle]::new($false, [Threading.EventResetMode]::ManualReset, "$name-ready")
    $payload = ConvertTo-Json -Compress -InputObject @{ executable = $executable; arguments = @($arguments) }
    $encodedPayload = [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($payload))
    $parentId = $PID
    $script = @"
`$gate = [Threading.EventWaitHandle]::OpenExisting('$name')
`$ready = [Threading.EventWaitHandle]::OpenExisting('$name-ready')
`$parent = [Diagnostics.Process]::GetProcessById($parentId)
[void]`$ready.Set()
`$released = `$false
for (`$i = 0; `$i -lt 300; `$i++) {
    if (`$gate.WaitOne(100)) { `$released = `$true; break }
    if (`$parent.HasExited) { exit 1 }
}
if (-not `$released) { exit 1 }
`$payload = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('$encodedPayload')) | ConvertFrom-Json
& `$payload.executable @(`$payload.arguments)
exit `$LASTEXITCODE
"@
    $encoded = [Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes($script))
    $process = $null
    try {
        $process = Start-Process -FilePath "pwsh" -ArgumentList @("-NoProfile", "-EncodedCommand", $encoded) -WorkingDirectory $directory -PassThru -NoNewWindow `
            -RedirectStandardOutput $output -RedirectStandardError $errorFile
        if (-not $ready.WaitOne(15000)) { throw "Local process did not initialize. Check $errorFile." }
        [EvidentDevJob]::Assign($job, $process.Handle)
        [void]$gate.Set()
        return $process
    } catch {
        if ($null -ne $process -and -not $process.HasExited) { $process.Kill() }
        throw
    } finally {
        $gate.Dispose()
        $ready.Dispose()
    }
}
