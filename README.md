# LaunchProof test

Tries LaunchProof end to end. The deal is invented and lives in the Partner Central sandbox. Merging a change in `infra` deploys one small queue to the test AWS account.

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
