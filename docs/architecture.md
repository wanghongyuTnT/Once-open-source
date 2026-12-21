# Architecture

Once uses native plugins and Skills for local host integration. The host owns conversation, model selection, tool execution, and user approvals. Once supplies local evidence and capability lifecycle services.

```mermaid
flowchart TD
    A["Codex / Claude Code"] --> H["Native Hooks and Skills"]
    H --> Q["Authorized events and local evidence"]
    Q --> L["Task projection and candidate validation"]
    L --> R["Versioned capabilities"]
    R --> D["Request discovery and run planning"]
    D --> A
```

## Components

| Module | Responsibility |
|---|---|
| `once/adapters` | Native plugins, event normalization, daily observation, host Skills and installation |
| `once/store` | Local SQLite events, evidence, project keys, migrations and maintenance |
| `once/learning` | Task segmentation, structured candidate compilation and teaching |
| `once/registry` | Immutable capability versions, bundles and publication gates |
| `once/verification` | Independent synthetic validation of supported workflows |
| `once/bridge` | Scoped discovery, planning, confirmation and verified execution |
| `once/assistance` | Build evidence and reproducible bug review |
| `once/scheduler` | Expiring, host-scoped work awaiting explicit processing |
| `once/console` | Optional local project views and management |
| `once/evaluation` | Reproducible synthetic and opt-in evaluation fixtures |

## Daily lifecycle

1. A native request hook verifies the project scope and authorization.
2. Authorized observations are minimized and queued. A daily project consumes bounded batches at request and checkpoint boundaries.
3. For a clearly supported new Boolean flag request, the local observer binds a temporary baseline and target through project-keyed digests. The checkpoint verifies the actual single-key change before storing structured evidence.
4. An eligible task can generate an independently validated candidate. The user approves activation.
5. A later matching request receives compact native hook context. The installed Skill calls the same discovery and execution services as the CLI.

Both hosts may share a local registry when configured with the same data directory. Capability versions and execution authorizations are scoped to the registered project.

## Scope

The current implementation demonstrates the fixed registry workflow end to end. The local CLI, stored evidence contracts, validation, and host guidance provide extension points for other independently verifiable workflows.
