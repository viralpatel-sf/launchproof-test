# LaunchProof test

Tries LaunchProof end to end. The deal is invented and lives in the Partner Central sandbox. Merging a change in `infra` deploys two small queues to the test AWS account.

## Install on your Terraform repository

### Before you start

You need:

- A Terraform repository on GitHub with the same owner as this one. This repository is private, so the other one must be private too.
- **Terraform state kept remotely**, for example in an S3 bucket. The workflows run on a new machine each time, so local state is lost and a deploy would create everything again.
- GitHub set up as an identity provider in AWS (`https://token.actions.githubusercontent.com`, audience `sts.amazonaws.com`).
- A customer AWS account, and a partner account with a deal in the Partner Central **Sandbox**.

### Steps

In the commands below, `OWNER` is the owner of this repository and `SHA` the commit you want to use.

1. In this repository, open **Settings → Actions → General → Access** and allow your other repositories to use it.
2. In your Terraform repository, copy [action/examples/launchproof.toml](action/examples/launchproof.toml) to `.launchproof.toml` and fill in your deal. Leave out `revenue_id` for now.
3. Copy the workflow files you need from [action/examples](action/examples) to `.github/workflows/`. Start with `launchproof.yml`, `launchproof-setup.yml`, `launchproof-deploy.yml`, `launchproof-approve.yml` and `launchproof-override.yml`.
4. In the copied files, replace `YOUR-ORG` with `OWNER` and `COMMIT-SHA` with `SHA`. If you renamed this repository, replace `launchproof-test` too. Set your Terraform folder and workspace, and add your state settings to `terraform init` if it needs them.
5. Create the AWS roles and add the repository variables. [action/README.md](action/README.md) lists what each role needs.
6. Merge the files from steps 2 to 4 into your main branch. GitHub can only run a workflow by hand once it is there.
7. Run **LaunchProof setup** and merge the change it makes. It adds the revenue ID.
8. Add that ID to your Terraform as the `aws-apn-id` tag, and open a pull request. The check should be green.

To try it, open a pull request that removes the tag. The check should turn red.

Diagrams: [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

## Who can change LaunchProof

This repository is private. Only authorised people get write access to it, so only they can change the tool.

In your Terraform repository, LaunchProof catches mistakes. It does not stop someone with write access there who changes the workflow files on purpose, because a pull request runs its own copy of the check. Give write access only to people you trust, and review every change to `.github/workflows/`.

## Blocking the merge

LaunchProof turns the check red when the tag is missing. Whether GitHub then stops the merge depends on the repository and your GitHub plan.

| Repository and plan | Can a red check block the merge? |
|---|:-:|
| Private repository, GitHub Free | ❌ |
| Public repository, GitHub Free | ✅ |
| Private repository, GitHub Pro or Team | ✅ |

**Private repository on GitHub Free:** the check fails and the comment says the merge is blocked, but **you can still merge the pull request**. GitHub doesn't enforce branch rules here, so don't merge a red pull request.

**Private repository on GitHub Pro or Team:** add this rule, and a pull request can't be merged until the check passes.

1. Open **Settings → Rules → Rulesets → New ruleset → New branch ruleset**.
2. Set **Enforcement status** to **Active**, and leave the **Bypass list** empty.
3. Under **Target branches**, choose **Add target → Include default branch**.
4. Turn on **Require a pull request before merging**.
5. Turn on **Require status checks to pass**, and add `LaunchProof`.
6. Click **Create**.

If `LaunchProof` isn't listed, open a pull request first so the check runs once.
