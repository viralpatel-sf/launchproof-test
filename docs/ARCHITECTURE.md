# Diagrams

A shape or line marked with 👤 is where a person decides or starts an action.

## Architecture

```mermaid
flowchart LR
  ENG((👤 Engineer))
  OWNER((👤 Deal owner or approver))

  subgraph GH[GitHub repository]
    PR[Pull request check]
    DEP[Deploy]
    CMD[PR comment commands: approve, reject, correct, share, override]
    OPS[Setup, record, history, overview, watch]
    OIDC[GitHub OIDC: short-lived AWS sign-in]
  end

  subgraph CUST[Customer AWS account]
    STATE[(Terraform state)]
    RES[Deployed resources]
    TAG[Resource Groups Tagging API]
  end

  subgraph PART[Partner AWS account, Partner Central Sandbox]
    MCP[Partner Central agent MCP server]
    SELL[Selling API]
    REV[Revenue Measurement API]
    REC[(S3 records bucket)]
    BR[Amazon Bedrock, optional]
    EB[Amazon EventBridge]
    SEC[(Secrets Manager: GitHub token)]
  end

  UP[(AWS upload bucket for the agent)]

  ENG -- opens PR --> PR
  OWNER -- comments --> CMD
  PR -- terraform plan --> STATE
  PR -- read deal and estimated spend --> SELL
  PR -. explain a failed check .-> BR
  DEP -- check the tag before applying --> DEP
  DEP -- terraform apply --> RES
  OIDC -- assume a role --> CUST
  OIDC -- assume a role --> PART
  DEP -- evidence file --> UP
  UP --> MCP
  SEC --> EB
  DEP -- confirm live tags --> TAG
  DEP -- evidence, propose Launched --> MCP
  CMD -- owner's decision --> MCP
  MCP --> SELL
  CMD -- verify stage --> SELL
  CMD -- record revenue share --> REV
  OPS -- create revenue ID --> REV
  OPS -- read deals --> SELL
  DEP --> REC
  CMD --> REC
  OPS --> REC
  EB -- deal changed, start watch --> OPS
```

## Business process

```mermaid
flowchart TD
  S[👤 Partner team runs setup: revenue ID for the deal] --> A[👤 Engineer opens a pull request]
  A --> B{Tag rules pass?}
  B -- No --> C[Check fails, fix suggested]
  C -- Engineer applies the fix --> B
  C -- "👤 Approver overrides with a reason" --> D
  B -- Yes --> D[👤 Merge]
  D --> T{Tag still in the plan?}
  T -- No --> U[Deploy stopped, nothing changed]
  U -- "👤 Approver overrides, then reruns" --> E
  T -- Yes --> E[Deploy]
  E --> F{Live tags confirmed?}
  F -- No --> G[Stop and report]
  F -- Yes --> H[Agent proposes moving the deal to Launched]
  H --> I{👤 Deal owner decides}
  I -- Reject --> J[Deal is not changed]
  I -- Correct --> H
  I -- Approve --> K[Agent updates the deal]
  K --> L[Stage verified in Partner Central]
  L --> M[👤 Deal owner sets the revenue share]
  M --> N[Share recorded for the month]
  N --> O[Overview and history show the result]
```

The pass or fail result comes from fixed rules, not AI. The optional Bedrock text only explains it.

The deal stage changes only after the deal owner approves. The revenue ID and revenue share are written only when a person runs setup or comments the share.

The check blocks a merge only when it is a required check in the repository settings.
