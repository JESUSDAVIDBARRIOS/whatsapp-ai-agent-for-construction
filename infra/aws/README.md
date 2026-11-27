# AWS demo infrastructure

This CloudFormation stack creates the AWS foundation for the synthetic FieldOps demo in the AWS region selected for your deployment:

- One small Amazon Linux 2023 EC2 host with a stable public IPv4 address.
- Caddy in front of the future app container for HTTPS using the supplied domain.
- One private, encrypted, single-AZ RDS for PostgreSQL instance and its RDS-managed master credential.
- A VPC with a public app subnet and two private DB subnets. There is no NAT Gateway, load balancer, or public database access.
- Systems Manager access through an EC2 instance role; inbound SSH is not opened.
- An optional Route 53 A record if an existing hosted-zone ID is provided.

The stack creates the infrastructure and an ECR repository. `deploy.ps1` builds the current workspace image, pushes it to ECR, and uses Systems Manager to run it on EC2. The instance reads the RDS-managed secret at runtime; the password is not placed in the repository, CloudFormation outputs, or deployment command. The app container is named `fieldops-app`, listens on port `8000`, and joins the Docker network named `fieldops`; Caddy obtains HTTPS certificates for the configured domain.

## Cost and account checks

The stack resources may incur usage charges, including:

- EC2 runtime, its encrypted 16 GiB EBS volume, and the public IPv4/EIP.
- RDS runtime, its minimum 20 GiB encrypted storage, backup storage, and the RDS-managed Secrets Manager secret.
- An existing Route 53 hosted zone if used; this template does not create one.

The template intentionally omits NAT Gateways and load balancers. The defaults (`t3.small` and `db.t4g.micro`) are examples, not a cost guarantee. Check current pricing and service availability for your account and region before deploying.

The RDS master credential is generated and stored by RDS in Secrets Manager; the password is never a CloudFormation parameter or output. The instance role may read this secret. That generated credential is an administrative DB user and is acceptable only for this synthetic demo; create a restricted application DB role before any real-data use.

## Parameters

| Parameter | Required | Default | Description |
|---|---:|---|---|
| `DemoDomainName` | Yes | — | Public DNS name for the demo (for example `demo.example.com`). |
| `HostedZoneId` | No | Empty | Existing Route 53 hosted-zone ID. Leave empty and create an A record manually if DNS is hosted elsewhere. |
| `AppInstanceType` | No | `t3.small` | `t3.small` or `t3.micro`; verify eligibility and cost. |
| `DBInstanceClass` | No | `db.t4g.micro` | `db.t4g.micro` or `db.t3.micro`; verify regional availability and cost. |
| `LatestAmiId` | No | Amazon Linux 2023 x86_64 | Public SSM parameter for the latest AL2023 AMI. |

If `HostedZoneId` is blank, point the domain's A record at the `AppPublicIp` stack output before expecting HTTPS to work. Caddy obtains its certificate after the DNS record resolves. Ports 80 and 443 are public; PostgreSQL and SSH are not.

## Validate and review before creating resources

Run from the repository root. Validation and change-set creation do not create the EC2/RDS resources; executing the change set does.

```powershell
aws cloudformation validate-template `
  --template-body file://infra/aws/stack.yaml `
  --region $env:AWS_REGION

aws cloudformation deploy `
  --template-file infra/aws/stack.yaml `
  --stack-name fieldops-demo `
  --region $env:AWS_REGION `
  --capabilities CAPABILITY_IAM `
  --parameter-overrides `
    DemoDomainName=demo.example.com `
    AppInstanceType=t3.small `
    DBInstanceClass=db.t4g.micro `
  --no-execute-changeset
```

Use your own DNS provider. Leave `HostedZoneId` blank unless the domain uses an existing Route 53 zone. Review the generated change set, especially the EC2/RDS classes, storage, and ECR repository, before executing it. After stack creation, point the chosen DNS A record at the `AppPublicIp` output, then run `./infra/aws/deploy.ps1` from the repository root with Docker Desktop running. HTTPS becomes available after DNS resolves and Caddy obtains a certificate.

For later code or credential updates, start Docker Desktop and run `& "infra/aws/deploy.ps1"` in PowerShell from the repository root. The script checks that the active AWS account matches the stack, builds and pushes a uniquely tagged image, syncs the supported app settings from `.env` into the standard-tier SecureString Parameter Store parameter `/fieldops/demo/app-config`, deploys through Systems Manager, and waits for `/health` to succeed against PostgreSQL. The image contains no `.env` file or runtime credentials. The EC2 role can read only the app configuration parameter and RDS secret, and can pull from the app ECR repository; image push happens from the developer machine. The script reads AWS credentials from the project's ignored `.env` (`AWS_ACCESS_KEY` and `AWS_SECRET_KEY`) or uses the standard AWS CLI credential chain.

For WhatsApp, configure the Meta webhook callback as `https://<your-domain>/webhooks/whatsapp`, set a private `WHATSAPP_VERIFY_TOKEN` that matches the token in your app configuration, and subscribe the app to message events. API credentials in `.env` do not automatically configure the Meta developer console.

## Database retention and cleanup

The DB instance is synthetic-only and uses `DeletionPolicy: Delete` and `UpdateReplacePolicy: Delete` to avoid leaving a billable snapshot when the demo stack is removed. Deleting the stack permanently deletes the database. Verify cleanup in the AWS console and check that no billable resources remain.
