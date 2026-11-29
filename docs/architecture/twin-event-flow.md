# Digital twin event flow (C4 level 3)

```mermaid
flowchart LR
  GH["GitHub webhooks<br/>(9 repositories)"] --> HOOKS
  OCT["Octopus subscription"] --> HOOKS
  EG["Azure Event Grid"] --> HOOKS
  POLL["Pollers<br/>(GitHub sync, Octopus, Azure, probes)"] --> CAP
  subgraph TWIN["ca-cmdemo1-twin"]
    HOOKS["/hooks/*<br/>signature check"] --> CAP["Durable capture<br/>twin.raw_intake_events<br/>(gzip body)"]
    CAP -->|"503 when capture fails<br/>(source redelivers)"| HOOKS
    CAP --> SB["Service Bus queue<br/>(intake transport)"]
    SB --> PROC["Intake processor"]
    PROC -->|"failure after retries"| DLQ["Dead letters<br/>/api/admin/deadletters(/replay)"]
    PROC --> JOURNAL["Journal<br/>dbo.ObservedEvents"]
    JOURNAL --> PROJ["Projections<br/>(work items, runs, deliveries, DORA)"]
    PROJ --> API["/api/*"]
    PROJ --> MCP["/mcp"]
    RET["Raw retention<br/>(archive whole days, then prune)"] --> CAP
    JRET["Journal retention<br/>(archive, compact)"] --> JOURNAL
  end
  RET --> BLOB["Blob raw-intake-archive"]
  JRET --> BLOB
  SQL[("Azure SQL Basic, 2 GB")] --- CAP
  SQL --- JOURNAL
```

Release gate vs capacity alarms (pipeline standard G11): the post-deploy check blocks on health, version, intake
answering and MCP; database usage, dead letters left from before, and the rebuild budget only alarm, so a release can
always ship the fix for a full database.
