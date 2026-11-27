param(
    [string]$StackName = "fieldops-demo",
    [string]$Region = $env:AWS_REGION
)

$ErrorActionPreference = "Stop"
if ([string]::IsNullOrWhiteSpace($Region)) { throw "Set AWS_REGION before deploying." }

function Invoke-AwsJson([string[]]$Arguments) {
    $result = & aws @Arguments
    if ($LASTEXITCODE -ne 0) { throw "AWS CLI command failed: aws $($Arguments[0]) $($Arguments[1])" }
    return ($result | ConvertFrom-Json)
}

# Support the credential names already used by this project's local .env,
# without printing or writing their values.
$envFile = Join-Path (Get-Location) ".env"
$localEnv = @{}
if (Test-Path -LiteralPath $envFile) {
    foreach ($line in Get-Content -LiteralPath $envFile) {
        if ($line -match '^\s*([^#=\s]+)\s*=\s*(.*?)\s*$') {
            $name = $Matches[1]
            $value = $Matches[2].Trim('"', "'")
            $localEnv[$name] = $value
            if ($name -eq "AWS_ACCESS_KEY") { $env:AWS_ACCESS_KEY_ID = $value }
            if ($name -eq "AWS_SECRET_KEY") { $env:AWS_SECRET_ACCESS_KEY = $value }
        }
    }
}
if (-not $env:AWS_ACCESS_KEY_ID -or -not $env:AWS_SECRET_ACCESS_KEY) {
    throw "Set AWS_ACCESS_KEY and AWS_SECRET_KEY in .env, or use the standard AWS CLI credential chain."
}

$stack = Invoke-AwsJson @("cloudformation", "describe-stacks", "--stack-name", $StackName, "--region", $Region, "--output", "json")
$outputs = @{}
foreach ($item in $stack.Stacks[0].Outputs) { $outputs[$item.OutputKey] = $item.OutputValue }
$repository = $outputs["AppImageRepositoryUri"]
$instanceId = $outputs["AppInstanceId"]
$domain = $outputs["DemoUrl"] -replace '^https://', ''
if (-not $repository -or -not $instanceId -or -not $domain) { throw "The stack is missing required app deployment outputs." }

$accountId = $repository.Split('.')[0]
$registry = $repository.Split('/')[0]
$databaseEndpoint = $outputs["DatabaseEndpoint"]
$databasePort = $outputs["DatabasePort"]
$imageTag = "demo-$(Get-Date -Format 'yyyyMMddHHmmss')"
$image = "${repository}:${imageTag}"
if (-not $databaseEndpoint -or -not $databasePort) { throw "The stack is missing its PostgreSQL endpoint outputs." }

$identity = Invoke-AwsJson @("sts", "get-caller-identity", "--output", "json")
if ($identity.Account -ne $accountId) {
    throw "The active AWS credentials are for account $($identity.Account), but stack $StackName uses account $accountId. No deployment changes were made."
}

& docker build --tag $image .
if ($LASTEXITCODE -ne 0) { throw "Docker image build failed." }
& aws ecr get-login-password --region $Region | & docker login --username AWS --password-stdin $registry
if ($LASTEXITCODE -ne 0) { throw "ECR login failed." }
& docker push $image
if ($LASTEXITCODE -ne 0) { throw "Pushing the image to ECR failed." }

$secretArn = $outputs["DatabaseSecretArn"]
$appConfigParameter = "/fieldops/demo/app-config"
$appConfigKeys = @(
    "AI_PROVIDER", "AI_CHAT_URL", "AI_MODEL", "AI_API_KEY", "AI_AUTH_HEADER", "AI_TIMEOUT_SECONDS",
    "GEMINI_THINKING_LEVEL", "VOICE_ENABLED", "VOICE_GEMINI_MODEL", "RESEARCH_ENABLED", "RESEARCH_PROVIDER",
    "RESEARCH_MODEL", "RESEARCH_API_KEY", "PUBLIC_BASE_URL", "LOG_LEVEL", "PROJECT_TIMEZONE", "DEFAULT_LANGUAGE",
    "WEB_ENABLED", "SIMULATOR_ENABLED", "SIMULATOR_TOKEN", "ADMIN_ENABLED", "ADMIN_USERNAME", "ADMIN_PASSWORD",
    "WHATSAPP_PHONE_NUMBER_ID", "WHATSAPP_BUSINESS_PHONE_NUMBER", "WHATSAPP_API_VERSION", "WHATSAPP_REMINDER_TEMPLATE",
    "WHATSAPP_REMINDER_TEMPLATE_LANGUAGE", "WHATSAPP_REMINDER_TEMPLATE_ES", "WHATSAPP_REMINDER_TEMPLATE_ES_LANGUAGE",
    "WHATSAPP_REMINDER_TEMPLATE_ES_PARAMETER", "WHATSAPP_REMINDER_TEMPLATE_EN", "WHATSAPP_REMINDER_TEMPLATE_EN_LANGUAGE",
    "WHATSAPP_REMINDER_TEMPLATE_EN_PARAMETER"
)
$appConfig = [ordered]@{}
foreach ($key in $appConfigKeys) {
    if ($localEnv.ContainsKey($key)) {
        $appConfig[$key] = $localEnv[$key]
    }
}
$appConfig["PUBLIC_BASE_URL"] = "https://$domain"
if (-not $appConfig.Contains("SYNTHETIC_ONLY")) { $appConfig["SYNTHETIC_ONLY"] = "true" }
$appConfigJson = $appConfig | ConvertTo-Json -Compress
if ([System.Text.Encoding]::UTF8.GetByteCount($appConfigJson) -gt 4096) {
    throw "The app configuration is larger than a standard SecureString parameter can store."
}
$parameterPayload = @{
    Name = $appConfigParameter
    Type = "SecureString"
    Tier = "Standard"
    Overwrite = $true
    Description = "FieldOps demo application runtime configuration"
    Value = $appConfigJson
} | ConvertTo-Json -Compress
$parameterFile = [System.IO.Path]::GetTempFileName()
try {
    [System.IO.File]::WriteAllText($parameterFile, $parameterPayload, [System.Text.UTF8Encoding]::new($false))
    $null = & aws ssm put-parameter --cli-input-json "file://$parameterFile" --region $Region --output json
    if ($LASTEXITCODE -ne 0) { throw "Could not update the encrypted app configuration parameter." }
}
finally {
    Remove-Item -LiteralPath $parameterFile -Force -ErrorAction SilentlyContinue
}

$remoteScript = @"
set -euo pipefail
REGION='$Region'
IMAGE='$image'
SECRET_ARN='$secretArn'
DOMAIN='$domain'
DATABASE_HOST='$databaseEndpoint'
DATABASE_PORT='$databasePort'
APP_CONFIG_PARAMETER='$appConfigParameter'
aws ecr get-login-password --region "`$REGION" | docker login --username AWS --password-stdin '$registry'
SECRET_JSON=`$(aws secretsmanager get-secret-value --secret-id "`$SECRET_ARN" --region "`$REGION" --query SecretString --output text)
DATABASE_URL=`$(python3 -c 'import json,sys,urllib.parse; s=json.load(sys.stdin); print("postgresql://"+urllib.parse.quote(s["username"],safe="")+":"+urllib.parse.quote(s["password"],safe="")+"@"+sys.argv[1]+":"+sys.argv[2]+"/fieldops?sslmode=require")' "`$DATABASE_HOST" "`$DATABASE_PORT" <<< "`$SECRET_JSON")
unset SECRET_JSON
APP_CONFIG_JSON=`$(aws ssm get-parameter --name "`$APP_CONFIG_PARAMETER" --with-decryption --region "`$REGION" --query Parameter.Value --output text)
python3 -c 'import json,sys; data=json.loads(sys.stdin.read()); f=open("/run/fieldops-app.env","w",encoding="utf-8"); [f.write(k+"="+str(v)+chr(10)) for k,v in data.items()]; f.close()' <<< "`$APP_CONFIG_JSON"
unset APP_CONFIG_JSON
chmod 600 /run/fieldops-app.env
docker pull "`$IMAGE"
docker rm -f fieldops-app >/dev/null 2>&1 || true
docker run --detach --name fieldops-app --restart unless-stopped --network fieldops --env-file /run/fieldops-app.env --env DATABASE_URL="`$DATABASE_URL" "`$IMAGE"
rm -f /run/fieldops-app.env
unset DATABASE_URL
for attempt in {1..30}; do
  if docker exec fieldops-app python -c 'import urllib.request; urllib.request.urlopen("http://127.0.0.1:8000/health", timeout=5)' >/dev/null 2>&1; then
    echo HEALTH_OK
    exit 0
  fi
  sleep 2
done
echo HEALTH_CHECK_FAILED
exit 1
"@

$parameterJson = @{ commands = @($remoteScript) } | ConvertTo-Json -Compress
$ssmParameterFile = [System.IO.Path]::GetTempFileName()
try {
    [System.IO.File]::WriteAllText($ssmParameterFile, $parameterJson, [System.Text.UTF8Encoding]::new($false))
    $command = Invoke-AwsJson @(
        "ssm", "send-command", "--instance-ids", $instanceId,
        "--document-name", "AWS-RunShellScript", "--parameters", "file://$ssmParameterFile",
        "--region", $Region, "--output", "json"
    )
}
finally {
    Remove-Item -LiteralPath $ssmParameterFile -Force -ErrorAction SilentlyContinue
}
$commandId = $command.Command.CommandId
Write-Host "Deployment command submitted. Waiting for the app container to start..."
for ($attempt = 0; $attempt -lt 60; $attempt++) {
    Start-Sleep -Seconds 5
    $invocation = Invoke-AwsJson @("ssm", "get-command-invocation", "--command-id", $commandId, "--instance-id", $instanceId, "--region", $Region, "--output", "json")
    if ($invocation.Status -eq "Success") {
        Write-Host "Image deployed with encrypted app settings; the PostgreSQL-backed health check passed at https://$domain."
        exit 0
    }
    if ($invocation.Status -in @("Failed", "Cancelled", "TimedOut", "Cancelling")) {
        Write-Host $invocation.StandardErrorContent
        throw "Remote deployment failed with status $($invocation.Status)."
    }
}
throw "Timed out waiting for the Systems Manager deployment command. Check command $commandId in AWS Systems Manager."
