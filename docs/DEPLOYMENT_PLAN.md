# Deployment

The repository includes an AWS CloudFormation and PowerShell example under `infra/aws`. It provisions a small demo environment, PostgreSQL, an app host, and an HTTPS reverse proxy.

Before deploying, review the AWS region, domain, account checks, parameter names, image repository, and environment variables for your own account. The deployment script expects local AWS credentials or a configured AWS CLI profile and reads app secrets from the ignored `.env` file.

This is a sample deployment, not a production operations platform. Add organization-specific access control, monitoring, backups, retention, and incident response before using business data.
