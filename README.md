# LaunchProof

[![Tests](https://github.com/viralpatel-sf/launchproof-test/actions/workflows/tests.yml/badge.svg)](https://github.com/viralpatel-sf/launchproof-test/actions/workflows/tests.yml)

One of the main ways AWS counts a partner's deal is the deal's `aws-apn-id` tag on the customer's resources, and one small Terraform edit can remove it without anyone noticing.
**LaunchProof blocks that pull request**, and after the deploy it asks the deal owner before the deal is moved to Launched.

A failed check looks like this on the pull request:

> ## ❌ Merge blocked. This change drops AWS credit on a live deal.
>
> | Resource | Problem |
> |---|---|
> | `aws_s3_bucket.data` | This change removes the aws-apn-id tag. |
>
> **How to fix it:** commit the suggestion LaunchProof left on the pull request.

## How it works

1. **Check.** A pull request runs `terraform plan`. Fixed rules decide whether every resource keeps the tag. No AI decides the result.
2. **Fix.** A red check comes with a suggestion that puts the tag back. An approver can override it, with a reason on record.
3. **Deploy.** After the merge, the tag is checked again before `terraform apply`, and the live tags are read back after it.
4. **Approve.** The Partner Central agent proposes moving the deal to Launched. Nothing changes until the deal owner approves in a pull request comment.
5. **Record.** The owner records the revenue share. History and an overview show what happened.

![Business process](docs/images/launchproof-process.png)

## Where a person decides

| Decision | Who | How |
|---|---|---|
| Merge | Engineer | Pull request |
| Let a failed check pass | Approver | `/launchproof override CODE reason` |
| Move the deal to Launched, reject or correct | Deal owner | `/launchproof approve CODE`, `reject` or `correct` |
| Record the revenue share | Deal owner | `/launchproof share` |
| Create a revenue ID | Partner team | Run the setup job |

## AWS services used

| Service | Calls | Used for |
|---|---|---|
| Partner Central agent MCP server | `sendMessage`, `getSession` | Propose and make the Launched update |
| Partner Central Selling API | `GetOpportunity`, `ListOpportunities`, `GetAwsOpportunitySummary` | Read deals and confirm the stage |
| Partner Central Revenue Measurement API | Revenue attributions and their monthly allocations | Revenue ID and revenue share |
| Resource Groups Tagging API | `GetResources` | Confirm the live tags |
| Amazon S3, Amazon EventBridge | | Records, and noticing deal changes |
| Amazon Bedrock (optional) | Claude | Explain a failed check in plain words |

![Architecture](docs/images/launchproof-architecture.png)

## Try it without AWS

With Python 3.11 or newer:

```bash
cd action
python3 -m launchproof --value ra-abc123def4567 < tests/fixtures/removed.json
```

It prints **FAIL** with two missing tags, which is the expected result for that sample.

## Tests

```bash
cd action
python3 -m pip install pytest -r requirements.txt -r requirements-explain.txt
python3 -m pytest -q
```

491 tests run without an AWS account.

## Limits

- Starts on **Sandbox** practice deals. Real deals are a setting that has not been tried yet.
- Checks the `hashicorp/aws` and `hashicorp/awscc` providers only.
- Disks, ECS tasks and values known only after deploy give a warning, not a block.
- The check runs the pull request's own copy of the workflow, so someone with write access could change it. Review every change to `.github/`.
- A private repository on GitHub Free can't require the check, so there it can't block a merge.

More in [action/README.md](action/README.md).

## Real deals

LaunchProof works on Partner Central's **Sandbox** unless you set the `LAUNCHPROOF_CATALOG` variable to `live`. In live, an approval changes a real deal. **Live has not been tested.** Before using it:

- Your product has an AWS Marketplace listing.
- The client agrees to carry your `aws-apn-id` tag on their resources.
- You have confirmed the exact tag value format with AWS.
- You use a separate records bucket, so practice and real history don't mix.
- The AWS stacks are updated with `Catalog` set to `AWS`.

## Marketplace agreement

The approval request shows the Marketplace offer linked to the deal, and whether this customer's account has an agreement for it. It only informs the deal owner and never blocks. To name an offer that isn't linked, add `marketplace_offer_id` to the deal in `.launchproof.toml`.

AWS Marketplace has no test copy, so this reads your real agreements even for a Sandbox deal. On a client role stack it is off until you set `ReadAgreements` to `yes`. In a public repository, everyone can see the offer and agreement IDs in the comment.

## Install

Two short workflow files and one AWS stack per account: see [docs/INSTALL.md](docs/INSTALL.md). All diagrams, including how the check decides and how AWS access works, are in [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

## About this repository

This repository holds the tool only. Your Terraform and deal details stay in your own repository, which calls LaunchProof from its workflows. It has no infrastructure of its own.

Anyone can read and copy this repository. Only approved collaborators can change it.

## License

[MIT](LICENSE)
