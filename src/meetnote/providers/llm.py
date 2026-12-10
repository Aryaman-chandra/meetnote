"""Pluggable LLM Note Extraction providers (Ollama, OpenAI-compatible, Anthropic, MCP Tool, None)."""

from __future__ import annotations

import json
import logging
import re
from typing import Any

import httpx

from meetnote.config import AppConfig, resolve_secret
from meetnote.models import Bookmark, MeetingNotes, TranscriptSegment, utc_now
from meetnote.providers.base import LLMProvider, ProgressCallback

logger = logging.getLogger(__name__)


NOTES_JSON_SCHEMA_HINT = """{
  "overview": "2-4 sentence executive summary of the meeting's purpose and outcome.",
  "topics": [
    {
      "title": "Concrete topic name",
      "start_time": "MM:SS or HH:MM:SS",
      "end_time": "MM:SS or HH:MM:SS",
      "summary": "Thorough explanation of what was actually said, debated, and concluded in this section.",
      "key_points": [
        "[MM:SS] Speaker: Specific fact, argument, metric, trade-off, or quote"
      ],
      "speakers": ["Me", "Remote 1"]
    }
  ],
  "decisions": [
    {
      "decision": "Exact decision made",
      "timestamp": "MM:SS or HH:MM:SS",
      "rationale": "Why this was decided / alternatives rejected",
      "decided_by": ["Me", "Remote 1"]
    }
  ],
  "action_items": [
    {
      "task": "Concrete deliverable or follow-up",
      "owner": "Speaker name or Unassigned",
      "deadline": "Explicit deadline if mentioned, else null",
      "timestamp": "MM:SS or HH:MM:SS",
      "status": "open"
    }
  ],
  "open_questions": [
    {
      "question": "Unresolved question, blocker, or risk raised",
      "timestamp": "MM:SS or HH:MM:SS",
      "context": "Brief context from the discussion"
    }
  ]
}"""


SYSTEM_PROMPT = """You are an exact, high-signal meeting analyst.
Unlike built-in meeting tools that only produce vague summaries, your job is to preserve EXACTLY what was said, debated, and decided, anchored to exact timestamps from the transcript.

Rules:
1. Ground every topic, decision, action item, and open question in exact timestamps from the transcript (e.g. "04:12" or "01:04:12").
2. Do NOT omit concrete details: preserve specific numbers, tool/library names, deadlines, disagreements, and speaker attributions.
3. Return ONLY valid JSON matching the requested schema — no markdown fences, no commentary outside JSON.
"""


def format_transcript_for_llm(segments: list[TranscriptSegment]) -> str:
    return "\n".join(
        f"[{seg.start_formatted} - {seg.end_formatted}] {seg.speaker}: {seg.text}"
        for seg in segments
    )


def format_bookmarks_for_llm(bookmarks: list[Bookmark] | None) -> str:
    if not bookmarks:
        return ""
    ordered = sorted(bookmarks, key=lambda b: b.timestamp_seconds)
    lines = []
    for bm in ordered:
        lbl = bm.label.strip() if bm.label and bm.label.strip() else "Important moment"
        lines.append(f"- [{bm.timestamp_formatted}] {lbl}")
    return "\n".join(lines)


def chunk_transcript_segments(
    segments: list[TranscriptSegment],
    max_chars: int = 14000,
) -> list[list[TranscriptSegment]]:
    if not segments:
        return []
    chunks: list[list[TranscriptSegment]] = []
    current: list[TranscriptSegment] = []
    cur_len = 0
    for seg in segments:
        line_len = len(seg.text) + len(seg.speaker) + 25
        if current and cur_len + line_len > max_chars:
            chunks.append(current)
            current = [seg]
            cur_len = line_len
        else:
            current.append(seg)
            cur_len += line_len
    if current:
        chunks.append(current)
    return chunks


def build_extraction_prompt(
    meeting_title: str,
    transcript_text: str,
    *,
    extra_instructions: str | None = None,
    chunk_info: str | None = None,
    bookmarks: list[Bookmark] | None = None,
) -> str:
    chunk_line = f"\nNote: {chunk_info}\n" if chunk_info else ""
    bm_text = format_bookmarks_for_llm(bookmarks)
    bookmarks_block = (
        f"\nUser-Bookmarked Key Moments (PAY SPECIAL ATTENTION to what was discussed, decided, "
        f"or assigned around these exact timestamps):\n{bm_text}\n"
        if bm_text
        else ""
    )
    extra = f"\nAdditional user instructions:\n{extra_instructions}\n" if extra_instructions else ""
    return (
        f"Meeting Title: {meeting_title}{chunk_line}{bookmarks_block}{extra}\n"
        f"Return valid JSON strictly matching this schema:\n{NOTES_JSON_SCHEMA_HINT}\n\n"
        f"Timestamped Transcript:\n{transcript_text}"
    )


def parse_notes_response(raw_text: str, generated_by: str) -> MeetingNotes:
    """Parse JSON from an LLM response (tolerating fenced code blocks) or fall back to raw markdown."""
    text = raw_text.strip()
    # Strip markdown JSON fences if present
    fenced = re.search(r"```(?:json)?\s*(\{.*\})\s*```", text, re.DOTALL)
    candidate = fenced.group(1) if fenced else text

    # Try locating outermost JSON object
    if not candidate.startswith("{"):
        start = candidate.find("{")
        end = candidate.rfind("}")
        if start != -1 and end > start:
            candidate = candidate[start : end + 1]

    try:
        data = json.loads(candidate)
        data["generated_by"] = generated_by
        data["generated_at"] = utc_now().isoformat()
        return MeetingNotes.model_validate(data)
    except Exception as exc:
        logger.warning("Could not parse structured JSON from %s (%s); preserving as raw markdown", generated_by, exc)
        return MeetingNotes(
            overview="",
            raw_markdown=raw_text.strip(),
            generated_by=generated_by,
            generated_at=utc_now(),
        )


def merge_chunk_notes(parts: list[MeetingNotes], generated_by: str) -> MeetingNotes:
    if len(parts) == 1:
        return parts[0]
    overviews = [p.overview.strip() for p in parts if p.overview.strip()]
    topics = [t for p in parts for t in p.topics]
    decisions = [d for p in parts for d in p.decisions]
    action_items = [a for p in parts for a in p.action_items]
    open_questions = [q for p in parts for q in p.open_questions]
    raw_chunks = [p.raw_markdown.strip() for p in parts if p.raw_markdown and p.raw_markdown.strip()]
    return MeetingNotes(
        overview=" ".join(overviews),
        topics=topics,
        decisions=decisions,
        action_items=action_items,
        open_questions=open_questions,
        raw_markdown="\n\n---\n\n".join(raw_chunks) if raw_chunks else None,
        generated_by=generated_by,
        generated_at=utc_now(),
    )


class NoneLLMProvider(LLMProvider):
    name = "none"
    description = "Transcript-only / MCP Agent mode — skip direct LLM call so your MCP agent can analyze & save notes."
    requires_api_key = False

    def is_available(self, config: AppConfig) -> tuple[bool, str | None]:
        return True, None

    async def extract_notes(
        self,
        *,
        meeting_title: str,
        segments: list[TranscriptSegment],
        config: AppConfig,
        model_override: str | None = None,
        extra_instructions: str | None = None,
        bookmarks: list[Bookmark] | None = None,
        on_progress: ProgressCallback | None = None,
    ) -> MeetingNotes | None:
        return None


class _ChunkedTextLLMProvider(LLMProvider):
    """Base class for LLM providers that accept (system_prompt, user_prompt) -> raw text."""

    async def _complete(
        self,
        system_prompt: str,
        user_prompt: str,
        *,
        config: AppConfig,
        model_override: str | None = None,
    ) -> tuple[str, str]:
        raise NotImplementedError

    async def extract_notes(
        self,
        *,
        meeting_title: str,
        segments: list[TranscriptSegment],
        config: AppConfig,
        model_override: str | None = None,
        extra_instructions: str | None = None,
        bookmarks: list[Bookmark] | None = None,
        on_progress: ProgressCallback | None = None,
    ) -> MeetingNotes | None:
        if not segments:
            return MeetingNotes(
                overview="No speech detected in recording.",
                generated_by=self.name,
            )

        chunks = chunk_transcript_segments(segments, max_chars=config.llm.max_chunk_chars)
        partial_notes: list[MeetingNotes] = []
        used_label = self.name

        for idx, chunk in enumerate(chunks, start=1):
            if on_progress:
                frac = (idx - 1) / max(1, len(chunks))
                on_progress(frac, f"Extracting notes with {self.name} (part {idx}/{len(chunks)})...")
            chunk_info = (
                f"This is part {idx} of {len(chunks)} of a longer meeting."
                if len(chunks) > 1
                else None
            )
            prompt = build_extraction_prompt(
                meeting_title,
                format_transcript_for_llm(chunk),
                extra_instructions=extra_instructions,
                chunk_info=chunk_info,
                bookmarks=bookmarks,
            )
            raw_text, used_label = await self._complete(
                SYSTEM_PROMPT,
                prompt,
                config=config,
                model_override=model_override,
            )
            partial_notes.append(parse_notes_response(raw_text, generated_by=used_label))

        if on_progress:
            on_progress(1.0, "Structured notes extracted")
        return merge_chunk_notes(partial_notes, generated_by=used_label)


class OllamaLLMProvider(_ChunkedTextLLMProvider):
    name = "ollama"
    description = "Local Ollama server (e.g. qwen2.5:3b, llama3.2:3b, mistral). 100% private."
    requires_api_key = False

    def is_available(self, config: AppConfig) -> tuple[bool, str | None]:
        base = config.llm.ollama_base_url.rstrip("/")
        try:
            with httpx.Client(timeout=1.5) as client:
                r = client.get(f"{base}/api/tags")
                if r.status_code == 200:
                    return True, None
                return False, f"Ollama returned HTTP {r.status_code}"
        except httpx.HTTPError:
            return False, f"Ollama not reachable at {base}"

    async def _complete(
        self,
        system_prompt: str,
        user_prompt: str,
        *,
        config: AppConfig,
        model_override: str | None = None,
    ) -> tuple[str, str]:
        base = config.llm.ollama_base_url.rstrip("/")
        model = model_override or config.llm.model or "qwen2.5:3b"
        payload = {
            "model": model,
            "stream": False,
            "format": "json",
            "options": {"temperature": config.llm.temperature},
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
        }
        async with httpx.AsyncClient(timeout=300.0) as client:
            resp = await client.post(f"{base}/api/chat", json=payload)
            resp.raise_for_status()
            data = resp.json()
        content = data.get("message", {}).get("content", "")
        return content, f"ollama:{model}"


class OpenAICompatibleLLMProvider(_ChunkedTextLLMProvider):
    name = "openai-compatible"
    description = "Any OpenAI-compatible API (OpenAI, Gemini, Groq, OpenRouter, LM Studio, llama-server)."
    requires_api_key = True

    def is_available(self, config: AppConfig) -> tuple[bool, str | None]:
        base = config.llm.api_base_url.strip()
        if not base:
            return False, "Set `llm.api_base_url`"
        key = resolve_secret(config.llm.api_key, config.llm.api_key_env)
        is_local = "127.0.0.1" in base or "localhost" in base
        if not key and not is_local:
            return False, f"Set `{config.llm.api_key_env}` or `llm.api_key`"
        return True, None

    async def _complete(
        self,
        system_prompt: str,
        user_prompt: str,
        *,
        config: AppConfig,
        model_override: str | None = None,
    ) -> tuple[str, str]:
        base = config.llm.api_base_url.rstrip("/")
        key = resolve_secret(config.llm.api_key, config.llm.api_key_env) or "local"
        model = model_override or config.llm.model or "gpt-4o-mini"
        payload: dict[str, Any] = {
            "model": model,
            "temperature": config.llm.temperature,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
        }
        headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
        async with httpx.AsyncClient(timeout=180.0) as client:
            resp = await client.post(f"{base}/chat/completions", headers=headers, json=payload)
            resp.raise_for_status()
            data = resp.json()
        content = data["choices"][0]["message"]["content"]
        return content, f"openai-compatible:{model}"


class AnthropicLLMProvider(_ChunkedTextLLMProvider):
    name = "anthropic"
    description = "Anthropic Claude Messages API."
    requires_api_key = True

    def is_available(self, config: AppConfig) -> tuple[bool, str | None]:
        key = resolve_secret(config.llm.anthropic_api_key, config.llm.anthropic_api_key_env)
        if not key:
            return False, f"Set `{config.llm.anthropic_api_key_env}` or `llm.anthropic_api_key`"
        return True, None

    async def _complete(
        self,
        system_prompt: str,
        user_prompt: str,
        *,
        config: AppConfig,
        model_override: str | None = None,
    ) -> tuple[str, str]:
        key = resolve_secret(config.llm.anthropic_api_key, config.llm.anthropic_api_key_env)
        model = model_override or config.llm.model or "claude-3-5-sonnet-latest"
        headers = {
            "x-api-key": key,
            "anthropic-version": "2023-06-01",
            "content-type": "application/json",
        }
        payload = {
            "model": model,
            "max_tokens": 4096,
            "temperature": config.llm.temperature,
            "system": system_prompt,
            "messages": [{"role": "user", "content": user_prompt}],
        }
        async with httpx.AsyncClient(timeout=180.0) as client:
            resp = await client.post(
                "https://api.anthropic.com/v1/messages", headers=headers, json=payload
            )
            resp.raise_for_status()
            data = resp.json()
        parts = [blk.get("text", "") for blk in data.get("content", []) if blk.get("type") == "text"]
        return "\n".join(parts), f"anthropic:{model}"


class MCPToolLLMProvider(LLMProvider):
    """Delegate note extraction to any external MCP server tool over stdio."""

    name = "mcp-tool"
    description = "Call an external MCP server/agent tool over stdio to analyze transcripts."
    requires_api_key = False

    def is_available(self, config: AppConfig) -> tuple[bool, str | None]:
        if not config.llm.mcp_command or not config.llm.mcp_tool_name:
            return False, "Configure `llm.mcp_command` and `llm.mcp_tool_name` in config.toml"
        return True, None

    async def extract_notes(
        self,
        *,
        meeting_title: str,
        segments: list[TranscriptSegment],
        config: AppConfig,
        model_override: str | None = None,
        extra_instructions: str | None = None,
        bookmarks: list[Bookmark] | None = None,
        on_progress: ProgressCallback | None = None,
    ) -> MeetingNotes | None:
        avail, reason = self.is_available(config)
        if not avail:
            raise RuntimeError(f"mcp-tool provider unavailable: {reason}")

        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        cmd = config.llm.mcp_command
        tool_name = model_override or config.llm.mcp_tool_name
        transcript_text = format_transcript_for_llm(segments)
        prompt = build_extraction_prompt(
            meeting_title,
            transcript_text,
            extra_instructions=extra_instructions,
            bookmarks=bookmarks,
        )

        # Build tool arguments by substituting template placeholders or using sensible defaults
        if config.llm.mcp_args_template:
            args = {}
            for k, v in config.llm.mcp_args_template.items():
                if isinstance(v, str):
                    args[k] = (
                        v.replace("{{title}}", meeting_title)
                        .replace("{{transcript}}", transcript_text)
                        .replace("{{prompt}}", prompt)
                    )
                else:
                    args[k] = v
        else:
            args = {
                "prompt": prompt,
                "meeting_title": meeting_title,
                "transcript": transcript_text,
            }

        if on_progress:
            on_progress(0.2, f"Calling MCP tool '{tool_name}'...")

        server_params = StdioServerParameters(command=cmd[0], args=cmd[1:])
        async with stdio_client(server_params) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                result = await session.call_tool(tool_name, arguments=args)

        text_parts = []
        for item in result.content:
            txt = getattr(item, "text", None)
            if txt:
                text_parts.append(txt)
        raw_text = "\n".join(text_parts).strip()

        if on_progress:
            on_progress(1.0, f"Received analysis from MCP tool '{tool_name}'")
        return parse_notes_response(raw_text, generated_by=f"mcp:{tool_name}")
