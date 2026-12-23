# AWS settlement audit

The `serverless/template.yaml` stack packages the existing settlement Lambda
behind an API Gateway HTTP API. Requests require AWS IAM SigV4 authorization and
an HMAC-SHA256 signature in `X-Webhook-Signature`. The Lambda writes JSON records
to the `settlements/` prefix of an encrypted, versioned S3 bucket. The bucket
is retained on stack deletion. CloudWatch receives the Lambda's structured logs.

The larger `template.yaml` describes additional auction infrastructure. It
requires separate networking, container images, configuration and deployment
review. The serverless stack can be validated independently.

## Validate locally

Install AWS SAM CLI and Python 3.12, then run from the repository root.

```sh
sam validate --lint --template-file aws/serverless/template.yaml
sam build --template-file aws/serverless/template.yaml --build-dir /tmp/auction-sam-build
python -m pytest -q backend/tests/test_aws_lambda_escrow.py
```

The GitHub Actions workflow performs these checks on Ubuntu. Unit tests mock
S3 and do not establish that an AWS deployment succeeded.

## Deploy to an AWS account

Deployment creates billable resources. Use an account and region you control,
review the change set and costs, and run `sam deploy --guided` from the built
stack directory after the build. Create a Secrets Manager secret with a
`webhook_secret` JSON field containing a unique value of at least 32 characters.
Supply its name or ARN as `SecretId`. The CloudFormation execution role needs
permission to resolve it. The larger template also expects a `db_password` field.
Keep credentials and secrets out of Git. The resolved value is stored in the
Lambda environment, so restrict access to its configuration. The sender must have `execute-api:Invoke` on
the endpoint, sign requests with SigV4 and calculate the HMAC over the exact
request body. Verify a signed request and its S3 object before claiming a live
deployment. Remove the retained bucket separately when appropriate.

See [AWS HTTP API authorization](https://docs.aws.amazon.com/serverless-application-model/latest/developerguide/sam-property-httpapi-httpapiauth.html).
