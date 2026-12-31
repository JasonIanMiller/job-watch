# Stores one of the two secrets Job Watch needs in Windows Credential Manager.
# Run it yourself, once for each:
#
#     .\set_secret.ps1 search-key      your JSearch (RapidAPI) key
#     .\set_secret.ps1 mail            your mailbox password, or an app password
#
# The secret is typed or pasted at a masked prompt. It is never echoed, logged, or
# written to a file. It is stored as UTF-16LE, on this PC only.
[CmdletBinding()]
param(
    [Parameter(Mandatory, Position = 0)]
    [ValidateSet('search-key', 'mail')]
    [string]$Secret
)

$ErrorActionPreference = 'Stop'
$kind = @{
    'search-key' = @{ Target = 'job-watch-search-key'; User = 'rapidapi'; What = 'the JSearch (RapidAPI) key' }
    'mail'       = @{ Target = 'job-watch-mail'; User = 'mailbox'; What = 'the mailbox password' }
}[$Secret]
$target = $kind.Target

Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;

public static class JobWatchCred
{
    [StructLayout(LayoutKind.Sequential, CharSet = CharSet.Unicode)]
    public struct CREDENTIAL
    {
        public uint Flags;
        public uint Type;
        public string TargetName;
        public string Comment;
        public System.Runtime.InteropServices.ComTypes.FILETIME LastWritten;
        public uint CredentialBlobSize;
        public IntPtr CredentialBlob;
        public uint Persist;
        public uint AttributeCount;
        public IntPtr Attributes;
        public string TargetAlias;
        public string UserName;
    }

    [DllImport("advapi32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    public static extern bool CredWriteW(ref CREDENTIAL credential, uint flags);
}
'@

$secure = Read-Host -AsSecureString "Paste $($kind.What), then press Enter"
if ($secure.Length -eq 0) { throw 'Nothing entered; nothing stored.' }

$blob = [Runtime.InteropServices.Marshal]::SecureStringToGlobalAllocUnicode($secure)
try {
    $credential = New-Object JobWatchCred+CREDENTIAL
    $credential.Type = 1                      # CRED_TYPE_GENERIC
    $credential.TargetName = $target
    $credential.UserName = $kind.User
    $credential.Comment = 'Used only by Job Watch'
    $credential.CredentialBlob = $blob
    $credential.CredentialBlobSize = $secure.Length * 2
    $credential.Persist = 2                   # CRED_PERSIST_LOCAL_MACHINE
    if (-not [JobWatchCred]::CredWriteW([ref]$credential, 0)) {
        $code = [Runtime.InteropServices.Marshal]::GetLastWin32Error()
        throw "CredWrite failed with Windows error $code."
    }
}
finally {
    [Runtime.InteropServices.Marshal]::ZeroFreeGlobalAllocUnicode($blob)
    $secure.Dispose()
}

Write-Host "Stored '$target' ($($credential.CredentialBlobSize / 2) characters)."
