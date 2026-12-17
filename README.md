# TaskVantage Payments

A small payments ledger used to demonstrate an **autonomous code-review agent that
has no secrets of its own**. Every pull request is reviewed by an AI agent running in
GitHub Actions. The agent's model credential lives in **Okta Privileged Access (OPA)**
and is released only to a workload that can prove, with GitHub's OIDC token, that it is
*this* repository's review workflow running on a pull request.

```
pull request opened
   -> GitHub Actions job requests an OIDC token (sub = repo:joevanhorn/taskvantage-payments:pull_request)
   -> sft wl authenticate: OPA validates the JWT against the workload connection,
      matches the workload role, issues a 15 minute OPA token
   -> sft secrets reveal: that role may reveal ONE secret, the Okta AI agent's signing key
   -> client_credentials at custom AS opa-workloads: the job is now the registered Okta AI agent
   -> sft wl authenticate again: OPA trusts that authorization server as a second workload connection
   -> sft secrets reveal: only the agent role may reveal the Bedrock credential
   -> agent assumes a Bedrock-only role and calls Claude Sonnet 5 on Bedrock
   -> agent reviews the diff with tools (read, search, run tests) and posts the review
   -> every hop is in the Okta System Log as pam.auth_token.issue / pam.secret.reveal
```

See [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) for the design, the OPA objects involved
and why this beats a an AWS access key that may only assume the Bedrock role repository secret.

## Repository layout

| Path | Purpose |
|---|---|
| `payments/` | The ledger service under review (charges, refunds, balances) |
| `tests/` | pytest suite the agent runs as part of its review |
| `agent/review_agent.py` | The autonomous reviewer (Anthropic SDK, tool use) |
| `.github/workflows/ai-code-review.yml` | OIDC -> OPA workload auth -> secret reveal -> review |
| `docs/` | Architecture and demo notes |

## Configuration (repository variables, not secrets)

| Variable | Example |
|---|---|
| `OPA_ADDR` | `https://taskvantage.pam.okta.com` |
| `SFT_TEAM` | `ofcto-workforce-prod` |
| `OPA_WORKLOAD_CONNECTION` | `github-actions-pr-review` |
| `OPA_WORKLOAD_ROLE` | `pr-review-agent` |
| `OPA_WORKLOAD_CONNECTION_OKTA` / `OPA_WORKLOAD_ROLE_OKTA` | `okta-ai-agent-pr-review` / `pr-review-okta-agent` |
| `AGENT_KEY_SECRET_NAME` | `okta-agent-key` |
| `SECRET_RESOURCE_GROUP` / `SECRET_PROJECT` / `SECRET_FOLDER` / `SECRET_NAME` | `AI-Agent-Secrets` / `code-review-agent` / `pr-review-agent` / `bedrock-credential` |
| `REVIEW_MODEL` / `BEDROCK_REGION` | `anthropic.claude-sonnet-5` / `us-east-1` |

There is intentionally no an AWS access key that may only assume the Bedrock role secret in this repository.
