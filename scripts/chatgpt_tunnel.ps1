# Uses an existing official OpenAI tunnel-client HTTP profile. No secrets in parameters.
[CmdletBinding()]
param(
    [Parameter(Mandatory=$true)][uri]$BaseUrl,
    [ValidatePattern('^[a-zA-Z0-9_-]+$')][string]$ProfileName='laicha',
    [switch]$Run
)
$ErrorActionPreference = 'Stop'
if ($BaseUrl.Scheme -ne 'https' -or $BaseUrl.UserInfo -or $BaseUrl.Query -or $BaseUrl.Fragment -or $BaseUrl.AbsolutePath -ne '/') {
    throw 'Use the HTTPS origin from MCP_PUBLIC_URL, without a path.'
}
$site = $BaseUrl.GetLeftPart([System.UriPartial]::Authority)
$meta = Invoke-RestMethod -Uri "$site/.well-known/oauth-protected-resource" -MaximumRedirection 0
$issuer = Invoke-RestMethod -Uri "$site/.well-known/oauth-authorization-server" -MaximumRedirection 0
if ($meta.resource -ne "$site/mcp" -or $meta.authorization_servers[0] -ne $site -or
    $issuer.issuer -ne $site -or $issuer.code_challenge_methods_supported -notcontains 'S256') {
    throw 'OAuth metadata mismatch. Check MCP_PUBLIC_URL and the HTTPS proxy.'
}
$tools = Invoke-RestMethod -Method Post -Uri "$site/mcp" -ContentType 'application/json' -MaximumRedirection 0 -Body '{"jsonrpc":"2.0","id":1,"method":"tools/list"}'
if ($tools.result.tools.name -notcontains 'estimate_event_query') { throw 'MCP discovery failed.' }
Write-Host "OAuth and MCP discovery OK: $site/mcp"
$clientPath = (Get-Command tunnel-client -CommandType Application -ErrorAction Stop | Select-Object -First 1).Source
& $clientPath doctor --profile $ProfileName --explain
if ($LASTEXITCODE -ne 0) { throw 'Tunnel doctor failed. Check the selected profile.' }
if ($Run) {
    & $clientPath run --profile $ProfileName
    exit $LASTEXITCODE
}
