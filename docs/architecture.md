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
| `once/procedures` | Bounded check observation, host-assisted workflow summaries, outcome provenance and project-scoped recall |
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

## Procedure memories

For supported Bash tool calls, Once records normalized step IDs and a classified result. A completed, authorized native turn is checked against its request, checkpoint and local project configuration digest. It can create an advisory record for each supported check category. A subsequent relevant request matches by exact category or Chinese/English vocabulary and receives a short context hint. The original host decides whether and how to execute the suggested checks.

## Multi-step workflows

The request hook opens a bounded, project-scoped observation for eligible development intents. Native tool completion events supply anonymous references and tool categories. The host uses `once-workflows` to inspect current observations and stage a structured summary containing topics, enumerated preconditions, ordered steps, optional existing file anchors and successful catalog checks. At the checkpoint Once rechecks event completeness, authorization, configuration, success provenance and revision. The completed workflow is advisory. Matching later development requests receive a short context with a relevant memory. A user correction can update the same topic with fresh evidence and revision matching.

## Module-aware workflow checks and recovery

Schema 15 records the observed working directory of a supported check. Workflow verification matches both the fixed command and its project-relative working directory, including the configuration fingerprints of ancestor modules. Explicit paths can disambiguate related workflows; equal top ranks remain advisory candidates. Local snapshots preserve keys and database evidence, and recovery into a fresh directory pauses projects and closes prior execution authorizations.
