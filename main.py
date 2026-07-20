#!/usr/bin/env -S uv run --script
# /// script
# dependencies = ["rich"]
# ///

"""Live viewer for agent JSONL event streams.

Pipes an agent CLI's JSONL event stream into a two-panel rich live display:

  * top panel    - streaming assistant output (thinking + message text), tailed
                   so the newest content is always visible.
  * bottom panel - one-line, truncated activity log: user messages, tool calls,
                   and tool results, most recent at the bottom.

Usage:
    agent-cli ... | python viewer.py
    cat pi-output.jsonl | python viewer.py --delay 0.03   # replay a file
    python viewer.py --help

By default the display runs on the terminal's alternate screen (fullscreen,
restores the prompt on exit). Pass --inline to keep the final frame inline.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any

from rich.layout import Layout
from rich.live import Live
from rich.panel import Panel
from rich.segment import Segment
from rich.text import Text

# Soft caps so the accumulated buffers never grow without bound during a long
# session. The tail rendering only ever shows what fits, so trimming old data
# costs nothing visible.
MAX_HISTORY_BLOCKS = 80
MAX_LOG_LINES = 200
ONE_LINE_CAP = 160  # generous; Panel width crops to the real width at render


# --------------------------------------------------------------------------- #
# Small text helpers
# --------------------------------------------------------------------------- #
def one_line(s: str, cap: int = ONE_LINE_CAP) -> str:
    """Collapse whitespace and truncate to at most `cap` visible chars."""
    s = " ".join(s.split())
    if len(s) <= cap:
        return s
    return s[: cap - 1].rstrip() + "\u2026"


def first_text(blocks: list[dict]) -> str:
    return " ".join(
        b.get("text", "") for b in blocks if b.get("type") == "text"
    ).strip()


def tool_summary(name: str, args: dict) -> str:
    """Render a tool call's arguments as a compact one-liner."""
    if name == "bash" and isinstance(args.get("command"), str):
        return f"$ {args['command']}"
    if not args:
        return name
    key, val = next(iter(args.items()))
    return f"{name} {key}={one_line(str(val))}"


def result_summary(result: Any) -> str:
    """Render a tool result's text content as a compact one-liner."""
    if isinstance(result, dict):
        content = result.get("content", [])
    elif isinstance(result, list):
        content = result
    else:
        content = []
    return one_line(first_text(content)) if content else "(no output)"


def render_assistant_message(message: dict) -> Text:
    """Render an assistant message snapshot to styled Text.

    Only thinking and text blocks are emitted here - tool-call blocks are
    reported via the activity log instead, keeping the top panel a clean stream
    of the model's reasoning and prose.
    """
    out = Text()
    for block in message.get("content", []):
        btype = block.get("type")
        if btype == "thinking":
            out.append(block.get("thinking", "") or "", style="dim italic")
            out.append("\n")
        elif btype == "text":
            out.append(block.get("text", "") or "")
            out.append("\n")
    return out


# --------------------------------------------------------------------------- #
# State
# --------------------------------------------------------------------------- #
@dataclass
class State:
    history_blocks: deque[Text] = field(default_factory=lambda: deque(maxlen=MAX_HISTORY_BLOCKS))
    current: Text | None = None          # streaming assistant message snapshot
    log_lines: list[Text] = field(default_factory=list)
    _tool_index: dict[str, int] = field(default_factory=dict)
    _seen_results: set[str] = field(default_factory=set)

    # status shown in panel titles
    cwd: str = ""
    model: str = ""
    provider: str = ""
    session: int = 0
    turn: int = 0
    turn_started_at: float = 0.0
    finished: bool = False

    # ---- log mutation ----------------------------------------------------- #
    def add_log(self, text: Text, tag: str | None = None) -> None:
        self.log_lines.append(text)
        if tag is not None:
            self._tool_index[tag] = len(self.log_lines) - 1
        if len(self.log_lines) > MAX_LOG_LINES:
            drop = len(self.log_lines) - MAX_LOG_LINES
            del self.log_lines[:drop]
            self._tool_index = {
                k: v - drop for k, v in self._tool_index.items() if v - drop >= 0
            }

    def update_tool_log(self, tag: str, text: Text) -> None:
        idx = self._tool_index.get(tag)
        if idx is not None and idx < len(self.log_lines):
            self.log_lines[idx] = text
        else:
            self.add_log(text, tag=tag)

    # ---- message lifecycle ------------------------------------------------ #
    def finalize_current(self) -> None:
        if self.current is not None:
            self.history_blocks.append(self.current)
            self.current = None


# --------------------------------------------------------------------------- #
# Renderables
# --------------------------------------------------------------------------- #
class TailBox:
    """Render a Text within a fixed region, showing only the last lines.

    `truncate=False` (top panel): long lines wrap, the tail that fits is shown.
    `truncate=True` (bottom panel): each line is cropped to one screen line
    (no_wrap), giving the "one line each" concise view.
    """

    def __init__(self, provider, truncate: bool = False):
        self._provider = provider
        self._truncate = truncate

    def __rich_console__(self, console, options):
        text = self._provider()
        if self._truncate:
            text.no_wrap = True
        # render_lines caps to options.height and returns only the FIRST lines,
        # but we want the LAST. Render with no height cap, then tail ourselves.
        unbounded = options.update(height=None)
        lines = console.render_lines(text, unbounded)
        height = options.height or len(lines)
        start = max(0, len(lines) - height)
        for line in lines[start:]:
            yield from line
            yield Segment.line()


# --------------------------------------------------------------------------- #
# Viewer: wires events -> state -> layout
# --------------------------------------------------------------------------- #
class Viewer:
    def __init__(self) -> None:
        self.state = State()

    # ---- layout ----------------------------------------------------------- #
    def make_layout(self) -> Layout:
        layout = Layout(name="root")
        layout.split_column(
            Layout(name="top", ratio=3, minimum_size=4),
            Layout(name="bottom", ratio=1, minimum_size=4),
        )
        return layout

    def build(self, layout: Layout) -> None:
        s = self.state
        top_title = f"[bold]assistant output[/]  [dim]|[/]  {s.model or '\u2026'}"
        if s.provider:
            top_title += f"  [dim]via[/] [cyan]{s.provider}[/]"
        bottom_title = (
            f"[bold]session {s.session}[/]  [dim]|[/]  turn [b]{s.turn}[/]"
            + (
                f"  [dim]|[/]  {time.strftime('%H:%M', time.localtime(s.turn_started_at))}"
                if s.turn_started_at
                else ""
            )
            + ("  [dim]|[/]  [green]done[/]" if s.finished else "")
        )
        layout["top"].update(
            Panel(
                TailBox(self._top_text, truncate=False),
                title=top_title,
                border_style="cyan",
            )
        )
        layout["bottom"].update(
            Panel(
                TailBox(self._bottom_text, truncate=True),
                title=bottom_title,
                border_style="green",
            )
        )

    # ---- providers (read live state at render time) ----------------------- #
    def _top_text(self) -> Text:
        # Bound the work done per frame: accumulate newest-first under a soft
        # character budget, then reverse to chronological order. This keeps
        # rendering fast for very long sessions while always showing the tail.
        budget = 65536
        parts: list[Text] = []
        size = 0
        current = self.state.current
        if current is not None:
            parts.append(current)
            size += len(current)
        for block in reversed(self.state.history_blocks):
            if parts and size + len(block) > budget:
                break
            parts.append(block)
            size += len(block)
        parts.reverse()
        t = Text()
        for part in parts:
            t.append_text(part)
        return t

    def _bottom_text(self) -> Text:
        t = Text(no_wrap=True)
        for i, line in enumerate(self.state.log_lines):
            if i:
                t.append("\n")
            t.append_text(line)
        return t

    # ---- event handling --------------------------------------------------- #
    def handle(self, event: dict) -> None:
        handler = getattr(self, f"_on_{event.get('type', '')}", None)
        if handler is not None:
            handler(event)

    def _on_session(self, e: dict) -> None:
        s = self.state
        # A new session begins: scope the turn counter and status flags to it
        # so they reflect the current session rather than a running total.
        s.session += 1
        s.turn = 0
        s.turn_started_at = 0.0
        s.finished = False
        s.cwd = e.get("cwd", "") or s.cwd
        s.model = e.get("model", "") or s.model
        s.provider = e.get("provider", "") or s.provider
        s.add_log(
            Text.assemble(
                ("SESSION ", "bold magenta"),
                (f"started  {one_line(s.cwd)}", "magenta"),
                no_wrap=True,
            )
        )

    def _on_agent_start(self, e: dict) -> None:
        self.state.add_log(Text("agent started", style="dim", no_wrap=True))

    def _on_turn_start(self, e: dict) -> None:
        s = self.state
        s.turn += 1
        s.turn_started_at = time.time()

    def _on_turn_end(self, e: dict) -> None:
        s = self.state
        # Fallback for tool results if tool_execution_* events weren't emitted.
        for tr in e.get("toolResults", []) or []:
            tcid = tr.get("toolCallId", "")
            if tcid in s._seen_results:
                continue
            s._seen_results.add(tcid)
            self._emit_tool_result(tcid, tr.get("toolName", ""), tr)

    def _on_agent_settled(self, e: dict) -> None:
        self.state.add_log(Text("agent settled", style="dim", no_wrap=True))

    def _on_agent_end(self, e: dict) -> None:
        s = self.state
        s.finalize_current()
        s.finished = True
        s.add_log(Text("agent finished", style="bold green", no_wrap=True))

    def _on_message_start(self, e: dict) -> None:
        s = self.state
        msg = e.get("message", {})
        role = msg.get("role")
        if role == "user":
            s.finalize_current()  # safety: close any open assistant block
            body = first_text(msg.get("content", []))
            s.add_log(
                Text.assemble(
                    ("USER  ", "bold cyan"),
                    (one_line(body) or "(empty)", "cyan"),
                    no_wrap=True,
                )
            )
        elif role == "assistant":
            s.finalize_current()
            s.current = render_assistant_message(msg)
            s.model = msg.get("model", "") or s.model
            s.provider = msg.get("provider", "") or s.provider

    def _on_message_update(self, e: dict) -> None:
        msg = e.get("message", {})
        if msg.get("role") == "assistant":
            self.state.current = render_assistant_message(msg)
            self.state.model = msg.get("model", "") or self.state.model
            self.state.provider = msg.get("provider", "") or self.state.provider

    def _on_message_end(self, e: dict) -> None:
        msg = e.get("message", {})
        if msg.get("role") == "assistant":
            self.state.current = render_assistant_message(msg)
            self.state.finalize_current()

    def _on_tool_execution_start(self, e: dict) -> None:
        s = self.state
        name = e.get("toolName", "")
        tcid = e.get("toolCallId", "")
        summary = tool_summary(name, e.get("args", {}) or {})
        s.add_log(
            Text.assemble(
                ("TOOL  ", "bold yellow"),
                (name, "yellow"),
                ("  " + summary, "yellow"),
                no_wrap=True,
            ),
            tag=tcid or None,
        )

    def _on_tool_execution_update(self, e: dict) -> None:
        # Streaming partial results would break the "one line each" contract,
        # so we leave the start line in place until execution ends.
        pass

    def _on_tool_execution_end(self, e: dict) -> None:
        s = self.state
        tcid = e.get("toolCallId", "")
        s._seen_results.add(tcid)
        self._emit_tool_result(tcid, e.get("toolName", ""), e.get("result", {}), e.get("isError", False))

    def _emit_tool_result(self, tcid: str, name: str, result: Any, is_error: bool = False) -> None:
        label = "ERROR " if is_error else "RESULT"
        style = "red" if is_error else "green"
        body = result_summary(result)
        line = Text.assemble(
            (f"{label} ", f"bold {style}"),
            (name, style),
            ("  " + body, style),
            no_wrap=True,
        )
        # update_tool_log falls back to add_log if the tool's start line was
        # trimmed or never seen, so this always lands somewhere visible.
        self.state.update_tool_log(tcid, line)


# --------------------------------------------------------------------------- #
# Main loop
# --------------------------------------------------------------------------- #
def main() -> None:
    ap = argparse.ArgumentParser(description="Live viewer for agent JSONL event streams.")
    ap.add_argument(
        "--delay",
        type=float,
        default=0.0,
        help="Seconds to sleep after each event. Useful for replaying a file: "
        "`cat file.jsonl | %(prog)s --delay 0.03`",
    )
    ap.add_argument(
        "--refresh",
        type=float,
        default=12.0,
        help="Live display refresh rate per second (default: 12).",
    )
    ap.add_argument(
        "--inline",
        action="store_true",
        help="Render inline instead of on the alternate screen. The final "
        "frame remains visible when the stream ends.",
    )
    args = ap.parse_args()

    viewer = Viewer()
    layout = viewer.make_layout()
    viewer.build(layout)

    # Alternate screen only makes sense when stdout is a terminal; fall back to
    # inline rendering when piped so the display still works.
    use_screen = (not args.inline) and sys.stdout.isatty()

    try:
        with Live(
            layout,
            refresh_per_second=args.refresh,
            screen=use_screen,
            transient=False,
        ):
            for raw in sys.stdin:
                raw = raw.strip()
                if not raw:
                    continue
                try:
                    event = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                viewer.handle(event)
                viewer.build(layout)
                if args.delay:
                    time.sleep(args.delay)
    except KeyboardInterrupt:
        # Live context restores the terminal on exit.
        pass


if __name__ == "__main__":
    main()
