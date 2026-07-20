# Agent JSONL Event Stream — Format Reference

This documents the JSONL event stream emitted by the agent CLI and consumed by
`viewer.py`. One JSON object per line, UTF-8, ordered by emission. The stream is
a **lifecycle**: session → agent → turns → messages → tool executions → end.

## Conventions

### Event envelope

Every line is an event. Every event has a top-level `type` string; all other
fields are type-specific. Unknown event types must be skipped, not fatal.

```
{ "type": "<event-type>", ...type-specific fields }
```

### Common shapes

These objects recur inside many events. They are described once here and
referenced by name below.

#### `Message`

A single conversational message. `role` determines the shape of `content`.

| field | type | present when |
|---|---|---|
| `role` | `"user"` \| `"assistant"` \| `"toolResult"` | always |
| `content` | `ContentBlock[]` | `user`, `assistant`. Absent for `toolResult` (uses flat fields instead). |
| `timestamp` | integer (ms since epoch) | `user`, `assistant`, `toolResult` — all roles. (Note: only `session.timestamp` is an ISO string; message timestamps are integer ms.) |
| `api` | string, e.g. `"openai-completions"` | `assistant` only |
| `provider` | string, e.g. `"openrouter"` | `assistant` only |
| `model` | string, e.g. `"z-ai/glm-5.2"` | `assistant` only |
| `usage` | `Usage` | `assistant` only. Always present; **zeroed** (all-0) while streaming, **populated** with real values on the final snapshot of the turn (last `message_update`, `message_end`, `turn_end.message`, `agent_end.messages[]`). |
| `stopReason` | `"stop"` \| `"toolUse"` \| `null` | `assistant` only |
| `responseId` | string, e.g. `"gen-1784500537-deDEvptB7cJrSp0okOQc"` | `assistant` only |
| `toolCallId` | string | `toolResult` only |
| `toolName` | string | `toolResult` only |
| `isError` | boolean | `toolResult` only |

The `toolResult` role uses flat fields (`toolCallId`, `toolName`, `content`,
`isError`, `timestamp`) instead of nesting everything under `content`.

#### `ContentBlock`

A discriminated union on `type`. One of:

- `{"type":"text","text":"<string>"}` — prose / message body.
- `{"type":"thinking","thinking":"<string>","thinkingSignature":"reasoning"}` — model reasoning. `thinkingSignature` is an opaque provider tag (observed value: `"reasoning"`).
- `{"type":"toolCall","id":"<string>","name":"<string>","arguments":<object>}` — a tool invocation. While streaming, extra transient fields appear: `"partialArgs":""` and `"streamIndex":<int>` (see *Streaming* below).
- `{"type":"toolResult", ...}` — appears only inside the flat `toolResult` message shape, not as a content block within `assistant.content`.

#### `Usage`

Token accounting on assistant messages. Always present; **zeroed** while
streaming, **populated** with real values on the final snapshot of each turn.

| field | type | meaning |
|---|---|---|
| `input` | integer | input tokens |
| `output` | integer | output tokens |
| `cacheRead` | integer | prompt-cache read tokens |
| `cacheWrite` | integer | prompt-cache write tokens |
| `reasoning` | integer | reasoning tokens (may be `0`) |
| `totalTokens` | integer | sum |
| `cost` | `Cost` | dollar breakdown |

#### `Cost`

All fields are floats (USD).

| field | meaning |
|---|---|
| `input` | input token cost |
| `output` | output token cost |
| `cacheRead` | cached-read cost |
| `cacheWrite` | cached-write cost |
| `total` | sum |

## Lifecycle

A well-formed stream follows this order. Items in `[brackets]` repeat per turn;
items in `{braces}` repeat per message within a turn.

```
session
agent_start
{ turn_start
  { message_start          (user, then assistant)
    message_update*        (streaming deltas; carries full snapshot)
    message_end
  }                         (assistant message, repeated if it emits tool calls)
  [ tool_execution_start    (one per tool call, parallel)
    tool_execution_update*  (partial results)
    tool_execution_end ]
  turn_end                   (carries assistant message + all toolResults) }
turn_end
agent_settled
agent_end                    (carries the full message history)
```

`toolResult` `message_start` events also appear in the stream (one per tool
result, after the assistant message that requested them and before the next
assistant message) — these mirror the results summarized in `turn_end.toolResults`.

## Event reference

### `session`

Emitted once, first line. Session metadata.

```json
{"type":"session","version":3,"id":"019f7c85-47e8-7efd-9aad-c7a1ba034928","timestamp":"2026-07-19T22:35:37.320Z","cwd":"/tmp/foo"}
```

| field | type | notes |
|---|---|---|
| `version` | integer | schema version. Observed: `3`. |
| `id` | string (UUIDv7) | session id |
| `timestamp` | string (ISO 8601, `...Z`) | NB: ISO string here, unlike the integer-ms timestamps used on messages. |
| `cwd` | string | absolute working directory |

### `agent_start`

```json
{"type":"agent_start"}
```

No payload. Signals the agent loop has begun.

### `turn_start`

```json
{"type":"turn_start"}
```

No payload. Bracket one agent turn. Turns nest with messages and tool executions
between this and `turn_end`.

### `turn_end`

Closes a turn. Carries the final assistant `Message` and every `toolResult`
produced during the turn.

```json
{"type":"turn_end","message":{...assistant Message...},"toolResults":[ {...toolResult...}, ... ]}
```

| field | type | notes |
|---|---|---|
| `message` | `Message` (assistant) | final assistant message of the turn |
| `toolResults` | `toolResult`[] | one per tool call this turn; empty if `stopReason==="stop"` |

Each `toolResult` entry has the flat shape: `role:"toolResult"`, `toolCallId`,
`toolName`, `content` (`ContentBlock[]`), `isError`, `timestamp` (int ms).

### `agent_settled`

```json
{"type":"agent_settled"}
```

No payload. The agent has reached a settled state (no more turns planned before
potential retry/exit).

### `agent_end`

Terminal. Carries the complete conversation.

```json
{"type":"agent_end","messages":[...all Messages in order...],"willRetry":false}
```

| field | type | notes |
|---|---|---|
| `messages` | `Message[]` | full history: `user`, `assistant`, `toolResult`, … in order. |
| `willRetry` | boolean | whether the agent will retry (observed `false`). |

### `message_start`

Opens a message. Emitted for `user`, `assistant`, and `toolResult` roles.

```json
{"type":"message_start","message":{...Message...}}
```

| field | type | notes |
|---|---|---|
| `message` | `Message` | for `assistant`: `content` starts `[]` and `usage` is zeroed; both populate as streaming progresses. |

For `user`: `content` is a `text` block array; `timestamp` is set.
For `toolResult`: the flat `toolResult` shape with `content`, `isError`,
`toolCallId`, `toolName`, `timestamp`.

### `message_update`

The streaming workhorse. Carries a delta in `assistantMessageEvent` **and** the
full assistant message snapshot in `message`. The snapshot is authoritative — a
consumer can ignore the delta subtypes and just re-render `message` each event.

```json
{"type":"message_update","assistantMessageEvent":{...},"message":{...assistant Message...}}
```

| field | type | notes |
|---|---|---|
| `assistantMessageEvent` | `AssistantMessageEvent` | the delta (see *Streaming*) |
| `message` | `Message` (assistant) | full snapshot; `content` accumulates, `usage` is zeroed until the last update of the turn, when it's populated |

### `message_end`

Closes a message. For `assistant`, carries the final snapshot with `usage`
populated and `stopReason` set.

```json
{"type":"message_end","message":{...Message...}}
```

| field | type | notes |
|---|---|---|
| `message` | `Message` | final. For `assistant`: `usage` populated (non-zero), `stopReason` ∈ `"stop"` \| `"toolUse"`. |

`stopReason` observed values: `"stop"` (turn done, no tool calls), `"toolUse"`
(turn ends with tool calls → expect `tool_execution_*` events and a next turn).

### `tool_execution_start`

A tool began executing. One per tool call.

```json
{"type":"tool_execution_start","toolCallId":"chatcmpl-tool-be554cabcf837025","toolName":"bash","args":{"command":"ls -la /tmp"}}
```

| field | type | notes |
|---|---|---|
| `toolCallId` | string | matches `toolCall.id` from the assistant message |
| `toolName` | string | e.g. `"bash"`, `"read"`, `"edit"` |
| `args` | object | tool-specific. `bash` uses `{"command":"..."}`. |

### `tool_execution_update`

Partial result streaming for a tool. May fire zero or more times per execution.

```json
{"type":"tool_execution_update","toolCallId":"...","toolName":"bash","args":{"command":"..."},"partialResult":{"content":[{"type":"text","text":"..."}],"details":{}}}
```

| field | type | notes |
|---|---|---|
| `toolCallId` | string | |
| `toolName` | string | |
| `args` | object | echoed from `tool_execution_start` |
| `partialResult` | object | `{"content": ContentBlock[], "details": {}}`. `content` may be `[]` early. `details` observed as either `{}` (empty) or `null`; reserved for structured tool data. |

A consumer wanting a concise one-line-per-tool view can ignore these and wait
for `tool_execution_end`.

### `tool_execution_end`

Tool finished. Carries the final result.

```json
{"type":"tool_execution_end","toolCallId":"...","toolName":"bash","result":{"content":[{"type":"text","text":"..."}]},"isError":false}
```

| field | type | notes |
|---|---|---|
| `toolCallId` | string | |
| `toolName` | string | |
| `result` | `{content: ContentBlock[]}` | final result text in `content[].text` |
| `isError` | boolean | `true` on tool failure |

## Streaming: `assistantMessageEvent`

The `assistantMessageEvent` field of `message_update` describes *what changed*.
Its `type` discriminates the delta. Two payloads recur:

- `delta` (string) — the text fragment appended (for `*_delta` events).
- `partial` (assistant `Message`) — the snapshot as of this delta.

| `assistantMessageEvent.type` | payload | meaning |
|---|---|---|
| `thinking_start` | `partial`, `contentIndex` | a thinking block opened |
| `thinking_delta` | `partial`, `contentIndex`, `delta` | append `delta` to the thinking block |
| `thinking_end` | `partial`, `contentIndex` | thinking block closed |
| `text_start` | `partial`, `contentIndex` | a text block opened |
| `text_delta` | `partial`, `contentIndex`, `delta` | append `delta` to the text block |
| `text_end` | `partial`, `contentIndex` | text block closed |
| `toolcall_start` | `partial`, `contentIndex` | a toolCall block opened; the block has `"partialArgs":""` and `"streamIndex":<int>` |
| `toolcall_delta` | `partial`, `contentIndex`, `delta` | append `delta` to `partialArgs` (the raw arguments JSON being streamed) |
| `toolcall_end` | `partial`, `contentIndex`, `toolCall` | the toolCall finalized; `toolCall.arguments` is now the parsed object and `partialArgs`/`streamIndex` are gone |

`contentIndex` is the position within `message.content` that the delta applies
to, letting a consumer update a single block without re-scanning the array.

### Consumer strategy

Because every `message_update` (and `message_end`, `turn_end`, `agent_end`)
carries the **full assistant message snapshot**, the simplest correct consumer
re-renders `message.content` from scratch on each event rather than stitching
deltas. `viewer.py` does this. The delta subtypes are useful only if you need
byte-level streaming UI (e.g. a cursor on the active block); they are otherwise
ignorable.

## Content-block reference (consolidated)

| `type` | where it appears | fields |
|---|---|---|
| `text` | `user.content`, `assistant.content`, tool results | `text` |
| `thinking` | `assistant.content` | `thinking`, `thinkingSignature` |
| `toolCall` | `assistant.content` | `id`, `name`, `arguments` (+ transient `partialArgs`, `streamIndex` while streaming) |
| (tool result flat shape) | `turn_end.toolResults[]`, `agent_end.messages[]` with `role:"toolResult"` | `role`, `toolCallId`, `toolName`, `content`, `isError`, `timestamp` |

## Field-type quick reference

- **Timestamps**: `session.timestamp` is an ISO-8601 string (`"2026-07-19T22:35:37.320Z"`). `Message.timestamp` is an **integer** of milliseconds since epoch, present on all roles (`user`, `assistant`, `toolResult`).
- **`usage`**: always present on assistant messages, but **zeroed** (all-0, `cost.total:0`) during streaming; **populated** with real values only on the final snapshot of each turn (last `message_update`, `message_end`, `turn_end.message`, final `agent_end.messages[]` entry).
- **`stopReason`**: `null` while streaming; `"stop"` or `"toolUse"` on the final assistant message.
- **`willRetry`** (`agent_end`): observed `false`.
- **`version`** (`session`): observed `3`.
