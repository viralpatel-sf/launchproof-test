# Install LaunchProof in your Terraform repository

## Before you start

You need:

- A Terraform repository on GitHub. This tool is public, so your repository can be public or private.
- **Terraform state kept remotely**, for example in an S3 bucket. Each run starts on a new machine, so local state is lost and a deploy would create everything again.
- A customer AWS account, and a partner account with a deal in the Partner Central **Sandbox**.

In the steps below, `SHA` is the full 40-character commit of this repository that you want to use, for example the commit of the latest release.

## 1. Create the AWS roles

| Account | CloudFormation template (in us-east-1) | What it creates |
|---|---|---|
| Customer | [client-account.json](../action/aws/client-account.json) | The plan role and the deploy role, and GitHub as an identity provider if needed |
| Partner, once | [partner-account.json](../action/aws/partner-account.json) | The records bucket (and a role for your own test repository). Set `Repository` to yours |
| Partner, per client repository | [client-role.json](../action/aws/client-role.json) | One role limited to that client's deals and records. Set `Environment` to `production`. `CreateCheckRole` = `yes` also adds the read-only role for deal details. `ReadAgreements` = `yes` also shows the [Marketplace agreement](../README.md#marketplace-agreement) |

The partner account must already have GitHub (`https://token.actions.githubusercontent.com`, audience `sts.amazonaws.com`) as an identity provider.

The plan role runs on pull requests, so anyone who can push a branch can use it. Its default policy can read all data in the customer account. Give it a narrower policy if you can.

## 2. Add the repository variables

| Variable | Value |
|---|---|
| `LAUNCHPROOF_PLAN_ROLE_ARN` | `PlanRoleArn` from the customer stack |
| `LAUNCHPROOF_DEPLOY_ROLE_ARN` | `DeployRoleArn` from the customer stack |
| `LAUNCHPROOF_TF_STATE_BUCKET` | Your state bucket, if `terraform init` needs it |
| `LAUNCHPROOF_PARTNER_ROLE_ARN` | `RoleArn` from the client role stack |
| `LAUNCHPROOF_STATE_BUCKET` | `RecordsBucket` from the partner stack |
| `LAUNCHPROOF_READ_ROLE_ARN` | Optional: `CheckRoleArn`, to show deal details in the check |
| `LAUNCHPROOF_CATALOG` | Optional: `sandbox` (default) or `live`. [Read this first](../README.md#real-deals) |
| `LAUNCHPROOF_APPROVERS` | Optional: GitHub usernames who can approve or override |
| `LAUNCHPROOF_EXPLAIN_MODEL` | Optional: Bedrock model ID for a plain-words explanation |

## 3. Add the workflows

1. Copy [launchproof.toml](../action/examples/launchproof.toml) to `.launchproof.toml` and fill in your deal. Leave out `revenue_id` for now.
2. Copy the two files in [examples/simple](../action/examples/simple) to `.github/workflows/`.
3. Replace `COMMIT-SHA` with `SHA` in both. If your Terraform is in a folder, set `terraform-directory`.
4. Under **Settings → Environments**, create `production` and limit its deployment branches to `main`.
5. If your repository allows only selected actions, add `viralpatel-sf/launchproof-test/*`, `aws-actions/configure-aws-credentials@*` and `hashicorp/setup-terraform@*`.
6. Merge these files into your main branch. GitHub can only run a workflow by hand once it is there.

Prefer one file for each job, so you can change the steps? Copy the files you need from [action/examples](../action/examples) instead, and see [action/README.md](../action/README.md) for the roles they need.

## 4. Create the revenue ID

1. Open **Actions → LaunchProof → Run workflow**, choose `setup`, and merge the change it makes.
2. Add the new ID to your Terraform as the `aws-apn-id` tag and open a pull request. The check should be green.

The setup job pushes a branch. If **Settings → Actions → General → Allow GitHub Actions to create and approve pull requests** is on, it also opens the pull request: close and reopen it once, because GitHub does not start checks on a pull request that a workflow opened. If the setting is off, the run gives you a link to open it yourself.

To try it, open a pull request that removes the tag. The check should turn red.

## Block the merge

A red check stops a merge only when the repository requires it. This works on public repositories, and on private ones with GitHub Pro or Team. **A private repository on GitHub Free can't require a check, so a red pull request can still be merged.**

1. Open **Settings → Rules → Rulesets → New ruleset → New branch ruleset**.
2. Set **Enforcement status** to **Active** and leave the **Bypass list** empty.
3. Under **Target branches**, choose **Add target → Include default branch**.
4. Turn on **Require a pull request before merging**.
5. Turn on **Require status checks to pass** and add the LaunchProof check. With the two short files it is listed as `launchproof / LaunchProof`; with separate files, as `LaunchProof`.
6. Click **Create**.

If the check isn't listed, open a pull request first so it runs once.

## Keep the deals overview private

The overview lists every deal of a partner. Run it only from a private repository of your own, with [launchproof-overview.yml](../action/examples/launchproof-overview.yml). The short files leave it out on purpose.
