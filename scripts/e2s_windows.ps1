#requires -Version 5.1

$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
$WarningPreference = 'SilentlyContinue'

$issues = New-Object 'System.Collections.Generic.List[string]'

$report = [ordered]@{
    schema = 1
    endpoints = [ordered]@{}
    bridges = [ordered]@{}
    incomplete_reads = $issues
    interpretation = 'PnP status cannot establish signal lock, PCI bus mastering, DMA, flash integrity or valid image delivery.'
}

function Read-DeviceProperty($device, $key) {
    try {
        (Get-PnpDeviceProperty -InstanceId $device.InstanceId -KeyName $key).Data
    }

    catch {
        # PnP errors can expose the device instance path.
        return $null
    }

}

function Get-PciSummary($device, $label) {
    if ($device.InstanceId -notmatch '^PCI\\VEN_([0-9a-f]{4})&DEV_([0-9a-f]{4})(?:&|\\)') {
        throw 'Missing PCI ID'
    }

    $summary = [ordered]@{
        pci_id = ('{0}:{1}' -f $Matches[1], $Matches[2]).ToLowerInvariant()
        status = $null
        problem_code = $null
        driver_version = $null
    }

    if ($device.Status -in 'OK', 'Error', 'Degraded', 'Unknown', 'Pred Fail',
        'Starting', 'Stopping', 'Service', 'Stressed', 'NonRecover', 'No Contact', 'Lost Comm') {
        $summary.status = [string]$device.Status
    }

    $problem = $device.ConfigManagerErrorCode

    if ($null -eq $problem) {
        $problem = Read-DeviceProperty $device 'DEVPKEY_Device_ProblemCode'
    }

    if ($null -ne $problem) {
        $summary.problem_code = [uint32]$problem
    }

    $version = Read-DeviceProperty $device 'DEVPKEY_Device_DriverVersion'

    if ($version -match '^[0-9]+(?:\.[0-9]+){1,3}$') {
        $summary.driver_version = [string]$version
    }

    foreach ($field in 'status', 'problem_code', 'driver_version') {
        if ($null -eq $summary[$field]) {
            $issues.Add("$label missing $field")
        }

    }

    return $summary
}

try {
    $pci = @{}
    $parents = @{}

    foreach ($device in (Get-PnpDevice -PresentOnly)) {
        if ($device.InstanceId -like 'PCI\*') {
            $pci[$device.InstanceId] = $device
        }

    }

    # The E2 and E2S have different subsystem IDs.
    $pattern = '^PCI\\VEN_DADA&DEV_0150&SUBSYS_1150DADA(?:&|\\)'

    foreach ($id in ($pci.Keys | Where-Object { $_ -match $pattern } | Sort-Object)) {
        $label = 'endpoint' + ($report.endpoints.Count + 1)
        $endpoint = Get-PciSummary $pci[$id] $label
        $endpoint.subsystem_id = 'dada:1150'
        $endpoint.parent = $null
        $report.endpoints[$label] = $endpoint

        $parent = Read-DeviceProperty $pci[$id] 'DEVPKEY_Device_Parent'

        if (-not $parent -or -not $pci.ContainsKey($parent)) {
            $issues.Add("$label missing PCI parent")
            continue
        }

        if (-not $parents.ContainsKey($parent)) {
            # Bridge labels are local to this scan.
            $bridge = 'bridge' + ($parents.Count + 1)
            $report.bridges[$bridge] = Get-PciSummary $pci[$parent] $bridge
            $parents[$parent] = $bridge
        }

        $endpoint.parent = $parents[$parent]
    }

}

catch {
    $issues.Add('Windows PnP inventory failed. Check that the PnpDevice module is available.')
}

$report | ConvertTo-Json -Depth 5

if ($issues.Count) {
    exit 2
}

if (-not $report.endpoints.Count) {
    exit 1
}

exit 0
