# LaunchProof

Blocks a pull request when its Terraform change would lose the AWS attribution tag for a deal. Fixed rules alone decide the result, using only Python 3.11+. Two optional extras add deal details from Partner Central and an AI explanation to the comment; neither can change the result. After the deploy, it asks a person to approve the Partner Central update.

## Set up the pull request check

1. Copy `examples/launchproof.toml` to `.launchproof.toml` in the root of your Terraform repository and fill in the deal.
2. Copy `examples/launchproof.yml` to `.github/workflows/launchproof.yml`. Replace `YOUR-ORG` and `COMMIT-SHA` (and `launchproof-test`, if you renamed the tool repository), and set the Terraform folder and workspace.
3. Add a repository variable, `LAUNCHPROOF_PLAN_ROLE_ARN`, with a **read-only** AWS role that GitHub Actions can assume through OIDC.
4. Open a pull request to see the check run. Then make **LaunchProof** a required status check on the main branch. Until you do, it reports problems but does not block merges. A private repository on GitHub Free can't require a check, so there a red pull request can still be merged.
5. Require code-owner review for `.launchproof.toml` and `.github/workflows/`, because a pull request can edit its own workflow.

The check always uses the config file from the base branch, so a pull request cannot change the tag it is tested against. Pull requests from forks stay blocked, because they get no AWS credentials.

LaunchProof offers the fix as a GitHub suggestion that you can commit: it puts back a deleted tag line, or adds the tag to a resource the pull request adds. GitHub only allows suggestions on changed lines, so in other cases the comment has a snippet to copy. A different existing value is never changed.

### Add deal details and an AI explanation (optional)

With a read-only role in the partner account, the comment also:

- warns when the customer's AWS account ID is missing from Partner Central or differs from the config file
- shows the deal's expected monthly AWS spend as the most that could be at risk. This is Partner Central's figure for the whole deal, not a price for the affected resources
- explains a failure in plain words, if you also choose a Claude model on Amazon Bedrock

1. In the partner account, create a policy from `aws/pr-check-policy.json`. It allows reading Sandbox deals and calling Claude Opus 5.6, nothing else. Remove the `ExplainFailures` part if you don't want the explanation.
2. Create a role with that policy and the trust policy in `aws/pr-check-trust-policy.json`, after replacing `PARTNER_ACCOUNT_ID` and the repository. Pull requests can use this role, so never give it write access.
3. Add the repository variable `LAUNCHPROOF_READ_ROLE_ARN`.
4. For the explanation, enable the model in Amazon Bedrock and add the variable `LAUNCHPROOF_EXPLAIN_MODEL` with the value `us.anthropic.claude-opus-5-6`. This model keeps requests for 30 days. LaunchProof sends it the deal name, tag key, and the names, types and statuses of the affected resources, never the plan.

If Partner Central or the model can't be reached, the check still runs and gives the same result. The comment says when deal details are unavailable.

To price the affected resources instead, pass an Infracost breakdown JSON file as the action's `costs` input. With neither source, the comment says "not available".

### Allow an override (optional)

When a change must be merged without the tag, a named person can allow it by commenting on the pull request with the code from the failed check and a reason of at least 10 characters:

```
/launchproof override CODE why this is acceptable
```

1. Copy `examples/launchproof-override.yml` to `.github/workflows/`, and replace `YOUR-ORG` and `COMMIT-SHA`.
2. The deal owner can override by default. To name other people, add `override_approvers = ["username"]` to the deal in `.launchproof.toml`.

The person, reason and time appear on the pull request, and in the records bucket if you have one. The code covers one exact set of problems, so a push that changes them needs a new override. Editing or deleting the override comment cancels it the next time the check runs. An approver can override their own pull request; require a review as well if you don't want that. A plan that can't be checked can't be overridden.

## Set up the launch job

After a deploy, LaunchProof reads the live tags back, asks the Partner Central agent to propose moving the deal to Launched, and posts the proposal on the merged pull request. Nothing changes until the deal owner replies. **It uses the Sandbox catalog unless the `LAUNCHPROOF_CATALOG` variable is `live`** (see [Real deals](../README.md#real-deals)).

```
/launchproof approve CODE
/launchproof reject CODE optional reason
/launchproof correct CODE what should be different
```

The code belongs to one exact proposal. If the deal changes or the agent's 47-hour window passes, LaunchProof posts a new proposal instead of acting on an old reply. A correction goes to the agent as an "override" with your message. The agent then has to ask again, and the corrected proposal needs its own approval. If the opportunity changes before that approval, LaunchProof reports it and stops.

1. Copy `examples/launchproof-deploy.yml` and `examples/launchproof-approve.yml` to `.github/workflows/`, and replace `YOUR-ORG` and `COMMIT-SHA`.
2. Create a private S3 bucket in the partner account for approval records.
The deploy workflow also checks the plan before it applies it, and stops if the tag would be lost and no approver has overridden it. Change `.launchproof.toml` in its own pull request: the deploy check ignores a version that was merged together with Terraform changes. This protects AWS where GitHub can't block the merge.

3. Create two AWS roles that GitHub Actions can assume through OIDC, and add these repository variables:

| Variable | Value |
|---|---|
| `LAUNCHPROOF_DEPLOY_ROLE_ARN` | Role in the customer's account. Your deploy permissions plus `tag:GetResources` |
| `LAUNCHPROOF_PARTNER_ROLE_ARN` | Role in the partner account. `partnercentral:GetOpportunity` and `partnercentral:UpdateOpportunity`, limited to the Sandbox catalog, plus `s3:GetObject`, `s3:PutObject` and `s3:ListBucket` on the records bucket |
| `LAUNCHPROOF_STATE_BUCKET` | Name of the records bucket |

`aws/partner-account.json` is a CloudFormation template that creates the partner role and the records bucket. The role also needs `partnercentral:UseSession` to talk to the agent, which the template includes.

**One role for each client.** `aws/partner-account.json` makes one role that can reach every sandbox deal and record, which is meant for your own test repository. For a client's repository, create a stack from `aws/client-role.json` instead. It reaches only the deals you list and that repository's records. Revenue IDs can still be listed by name, and new ones created, across the account.

**Limit who can approve.** Anyone who can change `.launchproof.toml` on the main branch can name a new deal owner. Set the repository variable `LAUNCHPROOF_APPROVERS` to a comma-separated list of usernames, and only they can approve, record a share or override, whatever the file says. Someone who can edit the workflows on the main branch can still remove this, so give write access only to people you trust.

Limit the partner role's trust policy to workflows on the main branch, so that a pull request cannot use it. The evidence is uploaded as a text file to AWS's own bucket, `aws-partner-central-marketplace-ephemeral-writeonly-files`, because the agent refuses files from anywhere else. The partner role can only write under its own account ID there. A copy stays in the records bucket, and the message holds the same text in case the file can't be used.

Some resource types cannot be read by AWS's tagging API. The evidence lists them as "not verified".

## Create the revenue ID

The revenue ID is the tag's value, so create it before the first tagged deploy.

1. Copy `examples/launchproof-setup.yml` to `.github/workflows/`, and replace `YOUR-ORG` and `COMMIT-SHA`.
2. Add the deal to `.launchproof.toml` without a `revenue_id` line.
3. Run the **LaunchProof setup** workflow. It creates the ID and pushes the config change to a new branch. Open the pull request from the link on the run page.

Running it again finds the same ID instead of making another. The partner role also needs `partnercentral:CreateRevenueAttribution`, `ListRevenueAttributions` and `GetRevenueAttribution`.

## Record the monthly revenue share

AWS links revenue to a deal one month at a time, and only once the deal is Launched. The deal owner comments on the deal's pull request:

```
/launchproof share 100
/launchproof share 40 2026-12 default
```

The second form names a month and a workspace. The comment is the approval, so only the deal owner's counts. LaunchProof reads the entry back from AWS before it reports success. If other deals on the same revenue ID would take the month above 100%, nothing is recorded, and the reply shows the total and what is left.

You can record this month, or last month until the 7th (UTC). A new percentage replaces the old one. The partner role also needs `partnercentral:ListRevenueAttributionAllocations`, `StartRevenueAttributionAllocationsTask` and `GetRevenueAttributionAllocationsTask`.

## Watch for stage changes and missing shares

Copy `examples/launchproof-watch.yml` to `.github/workflows/`, and replace `YOUR-ORG` and `COMMIT-SHA`. It reads each deal in the config file and:

- comments on the deal's open pull requests and its last deployed one when the stage in Partner Central changes. The first run only notes the current stage
- mentions the deal owner once if a Launched deal has no revenue share for last month. It does this from the 1st to the 7th (UTC), while the share can still be recorded

It uses the partner role and the records bucket, and never changes Partner Central.

It runs once a day for the reminder. To hear about stage changes as they happen, let Amazon EventBridge start it:

1. Create a fine-grained GitHub token for this repository only, with **Actions: read and write**. Set an expiry date, and replace the token before then.
2. In the partner account, in `us-east-1`, create a CloudFormation stack from `aws/opportunity-events.json` with the repository name and that token. It matches "Opportunity Updated" events from the Sandbox catalog only. AWS keeps the token in Secrets Manager, which has a small monthly charge.

## Keep a history of each deal

Every approval, override and Partner Central write is logged in the records bucket with the person and time. To add the check results and read it all in one place:

1. Copy `examples/launchproof-record.yml` and `examples/launchproof-history.yml` to `.github/workflows/`, and replace `YOUR-ORG` and `COMMIT-SHA`. The first expects the check's workflow to be named `LaunchProof`.
2. Run the **LaunchProof history** workflow and choose a workspace. The run's summary page lists everything that happened to that deal, oldest first.

The agent's conversations are kept in the same bucket.

## Set up the deals overview

One page lists every open sandbox deal as covered, at risk or missing an account ID, with a link to its pull request. A deal is at risk until a deploy has confirmed that its tag is live.

The page lists all your deals, so only your own team should see it. **Never add the overview workflow to a customer's repository.**

1. In each linked repository, copy `examples/launchproof-report.yml` to `.github/workflows/`. It records that repository's deals and failing pull requests in the records bucket, and reads nothing from Partner Central.
2. In a private repository that only your team can open, add a `.launchproof.toml` and copy `examples/launchproof-overview.yml` to `.github/workflows/`.
3. Give that repository its own role, and set it as the `LAUNCHPROOF_OVERVIEW_ROLE_ARN` variable. `aws/partner-account.json` creates it from the `OverviewRepository` parameter. It can list and read sandbox deals, but not change them.
4. Run the workflow, then open `deals.html` from the run's artifacts. It also runs every weekday morning.

To leave out old test deals, list them in the config file. The page says how many are hidden, and a deal that has a repository is always shown:

```toml
[overview]
hide = ["O1234567891"]
```

The page holds deal and customer names, so keep these repositories private when you move beyond the sandbox.

## Check a plan by hand

To try the rules without AWS or GitHub, run this in the `action` folder. It uses a saved plan with the tag removed, so it fails:

```bash
python3 -m launchproof --value ra-abc123def4567 < tests/fixtures/removed.json
```

To check your own plan:

```bash
terraform plan -out=plan.bin
terraform show -json plan.bin | python3 -m launchproof --value ra-abc123def4567
```

Use `--key` for a different tag key and `--json` for the full report. Exit codes: `0` pass or warn, `1` fail, `2` the plan could not be checked.

| Status | Meaning | Blocks |
|---|---|---|
| covered | The expected tag is present | No |
| missing | The tag is absent, or this change removes it | Yes |
| conflict | The key holds another value, so a person decides | Yes |
| unknown | The value is only known after deploy | No, warns |
| skipped | The resource type cannot be tagged | No |

Plan files can contain secrets. Do not upload them or commit real ones.

## Limits

- Only the `hashicorp/aws` and `hashicorp/awscc` providers are checked.
- A tag value that is known only after deploy gives a warning. The live tags are read back after the deploy.
- The check runs when Terraform files, the lock file or `.launchproof.toml` change. If other files feed your Terraform, add them to the workflow's file list.
- When the Partner Central agent asks for approval in plain words, the fields it will change can't be listed first. LaunchProof lists them after.

## Disks, ECS tasks and awscc

AWS creates some things from your resources. LaunchProof warns, without blocking, when:

- a server has the tag but its disks may not (add it to `volume_tags`)
- a launch template has no `tag_specifications` for its disks
- an ECS service doesn't set `propagate_tags`

`awscc` resources are blocked when the plan shows the tag is missing or wrong. They have no default tags, so tag each one. A warning appears only when the plan can't show it, for example a value known after deploy, or a resource that names its tags differently. After the deploy, their live tags are read back like other resources.

## Tests

Run these in the `action` folder:

```bash
python3 -m pip install pytest -r requirements.txt -r requirements-explain.txt
python3 -m pytest
```

`tests/make_fixtures.sh` rebuilds the plan fixtures with real Terraform.

## Sandbox test (T1 and T2)
[examples/sandbox-test.yml](examples/sandbox-test.yml) runs the two make-or-break checks against the real Partner Central sandbox, from GitHub:

1. In the partner AWS account, add GitHub as an identity provider: URL `https://token.actions.githubusercontent.com`, audience `sts.amazonaws.com`.
2. Create a role with the trust policy in [aws/github-trust-policy.json](aws/github-trust-policy.json) and the permissions in [aws/sandbox-test-policy.json](aws/sandbox-test-policy.json). The trust policy uses GitHub's newer identity format, which includes the owner and repository ID numbers.
3. Save the role's ARN as the repository variable `LAUNCHPROOF_SANDBOX_ROLE_ARN`.
4. In **Actions → Sandbox test → Run workflow**, run `check access` first. It changes nothing.
5. Run `run T1 and T2`. It creates one invented sandbox deal. The deal moves to Launched only if you tick the approval box.

## Full launch test

Runs the whole flow for real: a pull request, a deploy into a test AWS account, a live tag check, approval and a revenue share. The deal is invented and lives in the Partner Central sandbox.

If your repository is not the one named in the two stack templates, change their repository parameter when you create each stack.

1. In the test account, create a CloudFormation stack from [aws/test-account.json](aws/test-account.json). It makes a read-only role for pull requests, a deploy role that can only manage queues named `launchproof-test-*`, and a bucket for Terraform state. Choose `no` for `CreateGitHubProvider` if the account already has GitHub as an identity provider.
2. In the partner account, create a stack from [aws/partner-account.json](aws/partner-account.json). It makes the approval role (Sandbox catalog only) and the records bucket. The account must already have GitHub as an identity provider.
3. Save each stack's outputs as GitHub repository variables. The output descriptions give the variable names.
4. Run the **Sandbox test** workflow with `create launch test deal`.
5. In `.launchproof.toml`, set `opportunity_id` to that deal, `customer_account_id` to the test account's ID and `deal_owner` to your GitHub username. Delete the `revenue_id` line, then merge this change.
6. Run the **LaunchProof setup** workflow to create the revenue ID, and merge the change it makes.
7. Open a pull request that sets the `aws-apn-id` tag to that revenue ID. Use your own Terraform, or [the test queue](examples/launch-test/main.tf). Merge it, then reply to LaunchProof's comments.

Both stacks keep nothing expensive running. Empty the buckets before you delete the stacks.
