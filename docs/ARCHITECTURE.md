# Autonomous PR review with Okta Privileged Access workload identity

**Design and architecture note** for the TaskVantage Payments demo. Companion to the
recorded walkthrough.

## 1. The problem

Autonomous agents in CI need credentials: a model API key, often a bot token for the
system they act on. The default is a long-lived key pasted into repository secrets.
That key is a standing privilege. Anyone who can edit the workflow, open a pull request
from a branch with write access, or read the secrets store can use it, and nothing ties
its use back to a particular job. Rotating it means touching every repository that holds
a copy.

The agent itself is also a new kind of actor. It reads code, runs tests and posts reviews
without a human in the loop, so the question "who is this and why does it have this
credential" has to be answerable from the audit trail, not from a wiki page.

## 2. The approach

Treat the review job as **two chained workload identities** in Okta Privileged Access (OPA).
The first is the platform's own: GitHub's OIDC token for this run. OPA accepts it and lets it
reveal exactly one secret, the private key of an **Okta AI agent** registered for this reviewer
(`TaskVantage PR Review Agent`, Directory > AI Agents). The second identity is that agent: with
the key the job performs `client_credentials` (`private_key_jwt`) at a custom authorization server,
`opa-workloads`, whose audience is the OPA tenant and whose tokens carry `agent_id`, `agent_name`
and `agent_external_id`. OPA trusts that authorization server as a second workload connection.
Only the agent identity may reveal the model credential.

The mechanics of each hop are the same:

* The job proves who it is with the identity its platform already gives it: GitHub's
  OIDC token, signed by GitHub, carrying claims such as `repository`, `event_name` and
  `workflow_ref`.
* OPA validates that token against a **workload connection**, maps it to a **workload
  role** by claim conditions, and issues a short-lived OPA access token.
* A **security policy** names the role as principal and grants exactly two privileges on
  one secret folder: list and reveal.
* The agent's model credential sits in that folder as an OPA **secret**: an AWS access key whose
  only permission is to assume a Bedrock-only role in the account where Claude runs. The workflow
  reveals it into the job's memory for this run, masks it, and hands it to the agent process,
  which assumes the role for one hour and calls Claude Sonnet 5 on Amazon Bedrock. It is never
  stored in GitHub.
* Every hop lands in the Okta System Log (`pam.auth_token.issue`, `pam.secret.reveal`)
  with the workload as actor.

The repository holds no secret of its own. Its Actions configuration contains only
identifiers (tenant URL, team, connection and role names, secret path), all of which are
safe to publish.

## 3. Components

```
+---------------------------+          +------------------------------------------+
| GitHub                    |          | Okta Privileged Access (taskvantage team) |
|                           |          |                                          |
|  pull request ----------> |  (1)     |  workload connection                      |
|  ai-code-review.yml       | -------> |    github-actions-pr-review   (JWT)       |
|    permissions:           |  OIDC    |    jwks: token.actions.githubusercontent  |
|      id-token: write      |  JWT     |    conditions:                            |
|      pull-requests: write |          |      repository_owner == joevanhorn        |
|                           |  (2)     |      repository == joevanhorn/            |
|  sft wl authenticate ---> | <------- |                 taskvantage-payments       |
|                           |  OPA     |                                          |
|  sft secrets reveal ----> |  token   |  workload role  pr-review-agent           |
|                           |  (3)     |    requires connection above AND          |
|  agent/review_agent.py    | <------- |      event_name == pull_request            |
|    reads diff, runs tests |  secret  |      workflow_ref startswith               |
|    posts PR review        |  value   |        .../ai-code-review.yml@             |
|                           |          |                                          |
+---------------------------+          |  security policy PR-Review-Agent-Secrets  |
             |                          |    principals: [pr-review-agent]          |
             | (4) review               |    rule: secret folder pr-review-agent    |
             v                          |          privileges: list, reveal         |
      pull request page                 |                                          |
                                        |  secret  AI-Agent-Secrets /               |
                                        |    code-review-agent / pr-review-agent /  |
                                        |    bedrock-credential  {api_key: ...}      |
                                        +------------------------------------------+
                                                          |
                                                          v  (every hop)
                                                  Okta System Log
                                        pam.auth_token.issue, pam.secret.reveal
```

### GitHub side (`joevanhorn/taskvantage-payments`)

| Piece | Role |
|---|---|
| `.github/workflows/ai-code-review.yml` | Triggered on `pull_request`. Requests the OIDC token with `audience=<OPA tenant>`, runs `sft wl authenticate`, runs `sft secrets reveal`, launches the agent. Masks every token and the secret value. Writes an identity-chain table to the job summary. |
| `agent/review_agent.py` | The reviewer. Anthropic SDK (Bedrock Mantle client) with tool use (`read_file`, `list_files`, `search`, `run_tests`, `submit_review`). It explores the checked-out PR head, forms a verdict and posts a GitHub review with inline comments anchored to new-side diff lines. The footer states which workload identity and which OPA secret path were used. |
| Repository **variables** | Tenant URL, team, connection, role, secret path, model. No secrets. |

### Okta Privileged Access side (team `ofcto-workforce-prod`)

| Object | Name | What it decides |
|---|---|---|
| Resource group / project / folder | `AI-Agent-Secrets` / `code-review-agent` / `pr-review-agent` | Where agent secrets live. One folder per agent keeps the policy blast radius to that agent. |
| Secret | `bedrock-credential` (keys `aws_access_key_id`, `aws_secret_access_key`, `role_arn`, `external_id`, `region`, `model`, `aws_account`) | The model credential: an AWS access key for IAM user `opa-pr-review-agent` (account 026703081640, the only account whose SCP allows IAM users) whose single permission is `sts:AssumeRole` on `opa-pr-review-agent-bedrock` in 959737396568. That role may only invoke Anthropic models on Bedrock. Rotation is a new key pair plus a re-run of the setup workflow with `rotate_secret=true`. Plain-text secret (GA Sept 2026), so the runner needs no client-side decryption. |
| Operator group and policy | `AI-Agent-Secret-Operators`, `AI-Agent-Secrets-Operators` | Secrets in OPA are governed by policy, not by admin role. The GitOps service user sits in this group, and the policy lets it list, create, update and delete secrets in the folder but never reveal them. Humans who need to rotate get added here. |
| Workload connection (hop 1) | `github-actions-pr-review` (type JWT, TTL 900 s) | Trusts GitHub's JWKS with `repository_owner` and `repository` pinned. |
| Workload role (hop 1) | `pr-review-agent` | The connection above plus `event_name == pull_request` and `workflow_ref` starting with this workflow's path. |
| Secret (hop 1 target) | `okta-agent-key` | The AI agent's `private_key_jwt` credential, client id, token URL and scope. Policy `PR-Review-Agent-Secrets` lets the hop-1 role list and reveal this one secret. |
| Okta AI agent | `TaskVantage PR Review Agent` (`wlp29sw24l0QPbjNX1d8`) | The governed identity in Directory > AI Agents. Its service client `0oa29svafsfXwhdog1d8` (API services, `client_credentials`, `private_key_jwt`) carries the agent id, name and external id in its profile; Okta does not allow `client_credentials` on the agent's own workload client. |
| Custom authorization server | `opa-workloads` (`aus29svihmxpIRHik1d8`) | Audience is the OPA tenant URL; scope `opa.workload`; claims `agent_id`, `agent_name`, `agent_external_id`; one access policy scoped to the service client; `client_credentials` rule with 10-minute tokens. |
| Workload connection (hop 2) | `okta-ai-agent-pr-review` (type JWT) | Trusts the custom authorization server's JWKS with `cid` equal to the service client. |
| Workload role (hop 2) | `pr-review-okta-agent` | The connection above plus `cid` and `agent_id` equal to the registered agent. Policy `PR-Review-Okta-Agent-Secrets` lets it list and reveal only `bedrock-credential`. |

All five are created by `scripts/opa_workload_setup.py` in the GitOps repository
(`ofcto-workforce-taskvantage`), run by the `opa-workload-setup.yml` workflow with the
existing OPA service-user secrets. The script is idempotent and reuses objects by name.

## 4. Runtime sequence

1. A pull request is opened or updated. GitHub starts `ai-code-review.yml` with
   `id-token: write`.
2. The job asks GitHub for an OIDC token whose audience is the OPA tenant URL. The
   token's `sub` is `repo:joevanhorn/taskvantage-payments:pull_request`.
3. `sft wl authenticate --connection github-actions-pr-review --role-hint pr-review-agent`
   sends the JWT to OPA, which verifies it against GitHub's JWKS, checks the connection
   conditions and role requirements, and returns a 15-minute OPA token.
4. `sft secrets reveal` on `okta-agent-key`. The CI role may reveal this one secret. The System
   Log records `pam.secret.reveal` with the CI workload as actor.
5. The job builds a `private_key_jwt` assertion with that key and performs `client_credentials`
   at `opa-workloads`. Okta returns a 10-minute token whose `aud` is the OPA tenant and whose
   claims name the AI agent.
6. `sft wl authenticate --connection okta-ai-agent-pr-review --role-hint pr-review-okta-agent`
   presents that token. OPA verifies it against the authorization server's JWKS, matches `cid`
   and `agent_id`, and issues a second OPA token. The job now acts as the Okta AI agent.
7. `sft secrets reveal` on `bedrock-credential` succeeds for the agent role only. The System Log
   records a second `pam.secret.reveal`, with the agent as actor.
5. The workflow masks the credential, exports it to the agent process only, and runs the
   reviewer. The reviewer is checked out from the **base branch** into `.reviewer/`, so a pull
   request cannot edit the code that reviews it. The agent assumes `opa-pr-review-agent-bedrock`
   (external ID, one-hour session) and calls Sonnet 5 on Bedrock over SigV4.
6. The agent reads the diff, opens surrounding code, runs the tests, and calls
   `submit_review`. The workflow posts the review to the pull request with inline comments.
7. The job ends. The OPA token expires on its own. Nothing persists on the runner.

## 5. What this buys you

| Static key in repo secrets | OPA workload identity |
|---|---|
| Standing credential, valid 24x7 from anywhere | Credential released only to a job that can prove it is this repo's review workflow on a pull request |
| Any workflow in the repo can read it | Only the workflow named in the role's `workflow_ref` condition matches |
| No per-use audit beyond "a job ran" | `pam.auth_token.issue` and `pam.secret.reveal` per run, actor is the workload principal |
| Rotation means editing N repositories | Rotate once in OPA; every consumer gets the new value on its next run |
| Revocation means finding every copy | Deactivate the connection or role; the next run fails closed |
| The agent's identity is implicit | The agent is a named principal in OPA with its own policy |

## 6. Trust boundaries and residual risk

* **Why not a Bedrock API key.** Bedrock API keys are bound to IAM users. The org's service
  control policy denies `iam:CreateUser` in every account that can run Anthropic models, and the
  one account that allows users has Anthropic models blocked by AWS for new accounts. The
  vaulted AWS key plus a Bedrock-only role is the closest equivalent and keeps model traffic in
  the team's own AWS account.

* **The runner sees both secrets.** Anyone who can change the workflow on a branch that
  reaches `pull_request` can print them. Mitigations used here: values are masked line by
  line (GitHub's `::add-mask::` masks a single line; a multi-line PEM pushed through it once
  during this build, after which the agent key was rotated), the role matches only this
  workflow file, the reviewer runs from the base branch, and PRs from forks do not get
  `id-token: write` by default.
* **The agent key is a long-lived credential.** It is vaulted, revealed only to this workflow
  on pull requests, and rotation is a new key pair, a JWKS update on the service client, and a
  re-run of the setup workflow. For production, add branch protection and code-owner review on
  `.github/workflows/`.
* **The model provider sees the code.** Same as any hosted model; choose the data-handling
  terms you need. Nothing about the identity design changes that.
* **The review comment is advisory.** The agent uses the job's `GITHUB_TOKEN`, which has
  `pull-requests: write` only. It cannot merge or push.
* **OPA is now in the critical path of CI.** A tenant outage fails the review job closed.
  That is the correct failure mode for a credential release, but plan for it.

## 7. Extending the pattern

* Vault a bot account's GitHub token next to the model key so the review posts as a
  named bot identity rather than `github-actions[bot]`.
* Give a second agent (for example a dependency-upgrade agent) its own folder, role and
  policy. Nothing is shared between agents.
* Replace GitHub Actions with GitLab CI, CircleCI, GCP or AWS IAM: only the workload
  connection changes. The role, policy, secret and agent stay the same.
* Use the same role to grant the agent principal SSH to a test host, or a database
  password checkout, when a review needs to run integration tests against live services.

## 8. References

* Okta Privileged Access, Workloads: https://help.okta.com/oie/en-us/content/topics/privileged-access/pam-workloads.htm
* Okta blog, workload identity for automation: https://www.okta.com/blog/product-innovation/opa-workload-identity-automation/
* OPA API, workload connections and roles: https://developer.okta.com/docs/api/openapi/opa/opa/workload-connections
* GitHub Actions OIDC reference: https://docs.github.com/en/actions/reference/security/oidc
* Community lab this workflow borrows its `sft` steps from: https://github.com/fabiograsso/okta-lab-workloads
