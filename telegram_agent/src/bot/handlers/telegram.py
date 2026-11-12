"""Telegram bot handlers."""

import re
from asyncio import Event, Queue, create_subprocess_exec, create_task, gather, sleep
from contextlib import suppress
from datetime import datetime
from io import BytesIO
from logging import getLogger
from os import getenv
from pathlib import Path
from subprocess import DEVNULL, PIPE
from traceback import print_exc
from typing import Any
from wave import open as wave_open

import aiofiles.os  # ty: explicit submodule import
from dotenv import load_dotenv
from langchain.messages import HumanMessage
from telebot.types import InputFile, InputMediaPhoto, Message

from ...core import elevenlabs
from ...core.cancel import reset_active_turn_cancel, set_active_turn_cancel
from ...core.llm import (
    _OPENCODE_SESSION,
    LLM,
    can_listen,
    can_see,
    mark_alive,
    mark_dead,
)
from ...core.progress import (
    TurnTrackerPanel,
    default_max_lines,
    reset_progress_sink,
    reset_turn_tracker,
    set_progress_sink,
    set_turn_tracker,
)
from ...utils import Timer, extract_response
from ..abstract import AgenticBot, handler
from ..utils import audio_payload, unpack_user

load_dotenv()
TELEGRAM_CHAT_DEV = getenv("TELEGRAM_CHAT_DEV")
_RECEIVED_DIR = Path(getenv("DATA_DIR", "./data")) / "image_received"
_RECEIVED_DIR.mkdir(parents=True, exist_ok=True)

# STT providers sometimes prefix each transcribed chunk with a timestamp
# ("[00:01] ... 00:15 ..."), which is noise in the LLM context. Strip
# bracketed timestamps at any hour and plain zero-hour ones.
_VOICE_TS_RE = re.compile(
    r"(?:[\[(]\s*\d{1,2}:\d{2}(?::\d{2})?\s*[\])]|\b00:\d{2}(?::\d{2})?\b)\s*"
)


def _strip_voice_timestamps(text: str) -> str:
    """Remove transcription chunk timestamps and collapse leftover spaces."""
    return re.sub(r"[ \t]{2,}", " ", _VOICE_TS_RE.sub(" ", text)).strip()


async def _save_received_image(img_bytes: bytes) -> str:
    """Persist a received image to disk and return its path."""
    ts = datetime.now().astimezone().strftime("%Y%m%d_%H%M%S_%f")
    path = _RECEIVED_DIR / f"img_{ts}.jpg"
    async with aiofiles.open(path, "wb") as f:
        await f.write(img_bytes)
    return str(path)


async def _read_image(path: str) -> bytes:
    async with aiofiles.open(path, "rb") as f:
        return await f.read()


async def _elevenlabs_stt(
    media: list[dict], seconds: float | None = None
) -> str | None:
    """Transcribe an audio blob through ElevenLabs; None if it failed.

    A dedicated transcription endpoint needs no prompt and no multimodal chat
    model, so this is one request instead of a round-trip through an LLM.
    `seconds` feeds the local monthly budget guard. A failure parks the
    provider with mark_dead(), which lets the caller re-pick and fall back to
    the previous stt-capable chat model.
    """
    audio = media[0].get("data") or b""
    mime = media[0].get("mime_type") or "audio/ogg"
    try:
        text = await elevenlabs.transcribe(audio, mime=mime, seconds=seconds)
        mark_alive(elevenlabs.STT_PROVIDER)
        return text
    except Exception:
        mark_dead(elevenlabs.STT_PROVIDER)
        getLogger(__name__).warning("ElevenLabs STT failed", exc_info=True)
        return None


async def _media_to_text(
    media: list[dict],
    context: str = "",
    fast: bool = True,
    seconds: float | None = None,
) -> str:
    """
    Transcribe audio or describe images into text via a capable fallback LLM.

    Called when the main LLM lacks the matching multimodal capability.
    For images, returns a structured JSON description matching the
    `generate_image` schema so the agent can reuse it for edits or
    regeneration. Audio goes to a dedicated speech-to-text endpoint
    (ElevenLabs Scribe v2) when one is selected, and to a chat model
    otherwise. `fast` selects the fast helper model when available;
    transcription retries use the main capable model instead.
    """
    cap = "stt" if any("audio" in m.get("mime_type", "") for m in media) else "vision"
    helper = LLM.pick(cap, fast=fast)
    if cap == "stt" and helper == elevenlabs.STT_PROVIDER:
        text = await _elevenlabs_stt(media, seconds)
        if text is not None:
            return _strip_voice_timestamps(text)
        # ElevenLabs is parked: re-pick to fall back to an stt-capable model.
        helper = LLM.pick(cap, fast=fast)
    if not helper:
        return f"[Unsupported media: no {cap}-capable provider configured]"
    if cap == "stt":
        prompt = (
            "Transcribe this audio message verbatim in the same language the speaker uses. "
            "Preserve natural phrasing, filler words, and emotional tone. "
            "Do not translate, summarize, or paraphrase - write exactly what was said."
        )
    else:
        prompt = (
            "Analyze this image and return a SINGLE structured JSON object describing it "
            "in full detail, using the same schema as for image generation. The JSON must "
            "be valid and self-contained.\n\n"
            "Describe ALL content factually and completely - including nudity, sexual "
            "elements, violence, or any other sensitive content, exactly as it appears. "
            "Never censor, omit, euphemize, or soften your description of any visible "
            "element.\n\n"
            "Use these keys (omit any that don't apply):\n"
            '- `aspect_ratio`: e.g. "16:9", "9:16", "1:1"\n'
            '- `format`: "still image", "photograph", "illustration", "screenshot", etc.\n'
            '- `subject`: nested object with type, build, hair, face, clothing (or "nude" '
            "if naked), skin, pose, expression, and any other physical attributes\n"
            "- `composition`: framing, shot_type, camera_angle, subject_position, "
            "focal_region, quiet_field\n"
            "- `environment`: location, surfaces, props, weather\n"
            "- `camera`: capture_style, focus, depth_of_field, lens_feel\n"
            "- `lighting`: main_source, shadow, contrast\n"
            "- `color_treatment`: dominant_family, palette (list of named colors), "
            "focal_accent, saturation\n"
            "- `style_tags`: list of style descriptors\n"
            "- `visible_text`: any text visible in the image, verbatim\n"
            "- `prompt`: a rich, self-contained natural-language paragraph that "
            "synthesizes all fields into a vivid description someone could use to "
            "recreate the image exactly\n\n"
            "Return ONLY the JSON object, no markdown fences, no commentary."
        )
    if context:
        prompt += f"\n\nUser's message for context: {context}"
    parts = [{"type": "text", "text": prompt}, *media]
    response = await LLM.get(helper).ainvoke([HumanMessage(content=parts)])
    text = extract_response(response)[0].strip()
    return _strip_voice_timestamps(text) if cap == "stt" else text


# Long voice notes are decoded and transcribed in segments: the STT helper
# intermittently stops mid-transcript on long audio (observed 2026-09-15: a
# ~7-minute note came back as 38 seconds of text, finish_reason STOP, 577 of
# ~6200 expected chars), while short segments transcribe reliably. Every
# segment is checked against its spoken duration (>= ~10 chars per audio
# second for French speech) and retried, alternating between the fast and the
# main capable model, until it looks whole.
_STT_SEGMENT_SECONDS = 120
_STT_ATTEMPTS = 3
_STT_MIN_CHARS_PER_SECOND = 10.0
_STT_PCM_RATE = 16000


async def _decode_pcm(audio: bytes) -> bytes:
    """Decode compressed audio into raw 16 kHz mono s16le PCM via ffmpeg."""
    proc = await create_subprocess_exec(
        "ffmpeg",
        "-i",
        "pipe:0",
        "-f",
        "s16le",
        "-ac",
        "1",
        "-ar",
        str(_STT_PCM_RATE),
        "pipe:1",
        stdin=PIPE,
        stdout=PIPE,
        stderr=DEVNULL,
    )
    pcm, _ = await proc.communicate(audio)
    if proc.returncode != 0 or not pcm:
        raise RuntimeError("ffmpeg could not decode the voice note")
    return pcm


def _wav_segments(pcm: bytes) -> list[tuple[bytes, float]]:
    """Cut raw PCM into self-contained WAV segments, as (audio, seconds)."""
    step = _STT_PCM_RATE * 2 * _STT_SEGMENT_SECONDS  # 16-bit mono frames
    segments: list[tuple[bytes, float]] = []
    for offset in range(0, len(pcm), step):
        raw = pcm[offset : offset + step]
        buffer = BytesIO()
        with wave_open(buffer, "wb") as wav:
            wav.setnchannels(1)
            wav.setsampwidth(2)
            wav.setframerate(_STT_PCM_RATE)
            wav.writeframes(raw)
        segments.append((buffer.getvalue(), len(raw) / (_STT_PCM_RATE * 2)))
    return segments


async def _transcribe_segment(audio: bytes, mime: str, duration: float) -> str:
    """Transcribe one audio segment, retrying while it looks cut short.

    Anything below `_STT_MIN_CHARS_PER_SECOND` per audio second is treated as
    a truncated transcript and retried, alternating between the fast and the
    main capable model; the longest attempt wins. A dedicated endpoint is
    exempt: it either returns the whole segment or fails outright, so retrying
    would only multiply a billed - and on a free plan, scarce - request.
    """
    best = ""
    error: Exception | None = None
    dedicated = LLM.pick("stt", fast=True) == elevenlabs.STT_PROVIDER
    for attempt in range(1 if dedicated else _STT_ATTEMPTS):
        try:
            text = await _media_to_text(
                [{"type": "media", "data": audio, "mime_type": mime}],
                fast=attempt % 2 == 0,
                seconds=duration,
            )
        except Exception as exc:  # provider hiccup: try the next attempt
            error = exc
            continue
        if len(text) > len(best):
            best = text
        if not duration or len(best) >= duration * _STT_MIN_CHARS_PER_SECOND:
            break
    if not best and error is not None:
        raise error
    return best


async def _transcribe_voice(
    audio: bytes, duration: float | None, mime: str = "audio/ogg"
) -> str:
    """Transcribe a voice note or audio file, segmenting long audio."""
    if LLM.pick("stt", fast=True) == elevenlabs.STT_PROVIDER:
        # One request, no ffmpeg decode and no retry loop: a dedicated
        # endpoint has none of the LLM failure modes those guard against.
        return await _transcribe_segment(audio, mime, duration or 0.0)
    pcm: bytes | None = None
    if duration is None:
        # Audio files sent as documents carry no duration metadata: decode
        # once to derive it (and reuse the PCM for segmentation below).
        try:
            pcm = await _decode_pcm(audio)
            duration = len(pcm) / (_STT_PCM_RATE * 2)
        except Exception:
            getLogger(__name__).warning(
                "Audio decode failed, transcribing in one piece", exc_info=True
            )
            return await _transcribe_segment(audio, mime, 0.0)
    if duration <= _STT_SEGMENT_SECONDS * 1.25:
        return await _transcribe_segment(audio, mime, duration)
    try:
        segments = _wav_segments(pcm if pcm is not None else await _decode_pcm(audio))
    except Exception:
        getLogger(__name__).warning(
            "Audio decode failed, transcribing in one piece", exc_info=True
        )
        return await _transcribe_segment(audio, mime, duration)
    if len(segments) < 2:
        return await _transcribe_segment(audio, mime, duration)
    parts = await gather(
        *(_transcribe_segment(data, "audio/wav", secs) for data, secs in segments)
    )
    return " ".join(part for part in parts if part)


def _make_progress_sink(instance: AgenticBot, reply: Message) -> Any:
    """Build a progress sink that live-edits the reply message with a progress panel.

    Tools render their own panel (status line, session link, rolling logs)
    and emit it as one string; this sink replaces the model-text slot below
    the tool logs, so only actual panel changes trigger an edit.
    """

    async def sink(line: str) -> None:
        await instance.bot.edit(reply, line, model_text=True)

    return sink


@handler
async def telegram_report_issue(
    instance: AgenticBot, orig_msg: Message, reply_msg: Message, e: Exception | str
) -> None:
    """Report an issue to the admin and notify the user."""
    cause = "Agent" if isinstance(e, str) else "Telegram"
    error = f"\n{e}"
    instance.log.error(f"{cause} -> Exception: {e}")
    if TELEGRAM_CHAT_DEV:  # Report to admin
        user, name = unpack_user(orig_msg)
        await instance.bot.send(
            TELEGRAM_CHAT_DEV,
            instance.bot.logify(
                "Error",
                f"⚠️ {cause} issue detected on chat:\n[{orig_msg.chat.id}] {orig_msg.chat.title or 'Private'}\n[@{user}] {name}{error}",
            ),
        )
    if str(orig_msg.chat.id) != TELEGRAM_CHAT_DEV:  # Notify user
        await instance.bot.reply(
            reply_msg,
            instance.bot.logify(
                "Error",
                f"⚠️ Something went wrong with {cause}...\n🚒 Reported automatically to admin, meanwhile you can still try again.",
            ),
        )


def _user_admin(instance: AgenticBot, cmd: str) -> str:
    """Handle admin user-management commands: /allow-user, /list-user (alias
    /list-users), /ban-user."""
    name, _, arg = cmd.partition(" ")
    name = name.partition("@")[
        0
    ]  # /cmd@botname - Telegram appends the bot mention in groups
    arg = arg.strip()
    if name == "/allow-user":
        uid, sep, user = arg.partition("=")
        uid, user = uid.strip(), user.strip()
        if not sep or not uid.isdigit() or not user:
            return "⚠️ Usage: /allow-user user_id=name"
        instance.agent.add_allowed_user(uid, user)
        return f"✅ {user} ({uid}) can now talk to me."
    if name == "/ban-user":
        if not arg.isdigit():
            return "⚠️ Usage: /ban-user user_id"
        if instance.agent.is_admin(arg):
            return "⚠️ Can't ban an admin."
        if not instance.agent.remove_allowed_user(arg):
            return f"⚠️ {arg} is not in the allowed list."
        return f"🚫 {arg} can no longer talk to me."
    if name not in ("/list-user", "/list-users"):
        return "⚠️ Unknown user command. Try /allow-user, /list-user or /ban-user."

    # /list-user
    def fmt(title: str, users: dict[str, str]) -> str:
        return title + (
            "\n" + "\n".join(f"  {i}: {n}" for i, n in users.items())
            if users
            else "\n  (none)"
        )

    return "\n".join(
        [
            fmt("👑 Admin:", instance.agent._group_users("admin")),
            fmt("👥 Allowed:", instance.agent._group_users("allowed")),
        ]
    )


@handler
async def telegram_chat(
    instance: AgenticBot, msg: Message, overwrite: Message | None = None
) -> None:
    """Queue a chat message and supersede any running turn in that chat.

    Telegram delivers updates concurrently, so a user can send another message
    while the previous turn is still running. Instead of rejecting it with a
    "still working..." reply or making the user wait for the previous run to
    finish, the new message interrupts the active turn at its next step and the
    per-chat worker runs it immediately after. The interrupted turn's history
    (checkpointer state keyed by chat id) is preserved, so the new turn resumes
    with the new message in context - and turns still never overlap, which
    keeps the shared conversation history consistent. Different chats stay
    fully independent.
    """
    timer = instance.log.received(msg)
    # Reject anonymous users and users not in admin or allowed - no reply at all.
    # Relay-injected messages carry message_id 0 (Telegram never sends it) and
    # already passed token auth, so they skip the allowlist.
    if not msg.from_user or (
        msg.message_id != 0 and not instance.agent.is_allowed(msg.from_user.id)
    ):
        return
    if msg.text in ["/start", "/help"]:
        await instance.bot.send(msg, "🌟 Welcome! How can I help you?")
        return
    if msg.text == "/tts":
        user_id = msg.from_user.id if msg.from_user else 0
        current = instance.tts_enabled.get(user_id, False)
        instance.tts_enabled[user_id] = not current
        state = "on 🔊" if not current else "off 🔇"
        await instance.bot.send(msg, f"TTS is now {state}")
        return
    cmd = msg.text or ""
    if cmd.split(" ")[0].partition("@")[0] in (
        "/allow-user",
        "/list-user",
        "/list-users",  # plural alias
        "/ban-user",
    ):
        if not instance.agent.is_admin(msg.from_user.id):
            return  # Admin-only: silently ignored for everyone else
        await instance.bot.send(msg, _user_admin(instance, cmd))
        return

    chat_id = msg.chat.id
    if msg.text == "/cancel":
        if chat_id in instance.cancel_events:
            instance.cancel_events[chat_id].set()
            await instance.bot.send(msg, "⏹️ Cancelling...")
        else:
            await instance.bot.send(msg, "Nothing to cancel.")
        return

    # Enqueue and make sure a worker is draining this chat's queue.
    queue = instance.chat_queues.setdefault(chat_id, Queue())
    queue.put_nowait((msg, overwrite, timer))
    # A message arriving while a turn runs supersedes it: signal the active
    # turn to stop at its next step so the user never waits for the previous
    # run to finish; the worker picks this message up right after.
    if (active := instance.cancel_events.get(chat_id)) is not None:
        active.set()
    worker = instance.chat_workers.get(chat_id)
    if worker is None or worker.done():
        instance.chat_workers[chat_id] = create_task(_chat_worker(instance, chat_id))


async def _chat_worker(instance: AgenticBot, chat_id: int) -> None:
    """Drain one chat's FIFO queue, running exactly one turn at a time.

    Serialising turns per chat keeps the conversation history consistent (the
    checkpointer state for a chat id is never read or written by two turns at
    once), while different chats keep running independently. A new message
    interrupts the active turn (see `telegram_chat`), so the queue never makes
    the user wait for a previous run to finish. The queue is unbounded; capping
    it is only worth it if one chat ever floods it.
    """
    queue = instance.chat_queues[chat_id]
    try:
        while not queue.empty():
            msg, overwrite, timer = queue.get_nowait()
            try:
                await _run_turn(instance, msg, overwrite, timer)
            except Exception:
                print_exc()
    finally:
        instance.chat_workers.pop(chat_id, None)
        instance.chat_queues.pop(chat_id, None)


async def _run_turn(
    instance: AgenticBot, msg: Message, overwrite: Message | None, timer: Timer
) -> None:
    """Run one agent turn for a chat; `_chat_worker` prevents concurrency."""
    chat_id = msg.chat.id

    # Claim the cancel slot for this turn: /cancel sets it to abort mid-run.
    # This must happen before any await to avoid a TOCTOU race.
    cancel_event = Event()
    instance.cancel_events[chat_id] = cancel_event
    # Expose the event to in-process tools so a turn blocked in a long tool can
    # yield to a newer same-chat message instead of finishing the tool first.
    cancel_token = set_active_turn_cancel(cancel_event)

    # Consume pending images for this chat
    pending = instance.pending_media.pop(msg.chat.id, [])
    if pending:
        img_paths = [p for _, p in pending]
        main = LLM.pick()
        if can_see(main):
            existing = getattr(msg, "media", [])
            msg.media = [  # ty: ignore[missing-attribute]
                *existing,
                *[
                    {"type": "media", "data": img, "mime_type": "image/jpeg"}
                    for img, _ in pending
                ],
            ]
            paths_str = "\n".join(f"  - {p}" for p in img_paths)
            msg.text = (
                f"{msg.text or ''}\n\n[Received image files:]\n{paths_str}".strip()
            )
        else:
            # Describe each image individually and persist descriptions to disk
            # so the agent can reference them later even after context loss.
            desc_parts = []
            media_token = _OPENCODE_SESSION.set(str(chat_id))
            try:
                for img_bytes, img_path in pending:
                    media_dicts = [
                        {"type": "media", "data": img_bytes, "mime_type": "image/jpeg"}
                    ]
                    desc = await _media_to_text(media_dicts, msg.text or "")
                    desc_path = str(
                        Path(img_path).parent / f"{Path(img_path).stem}_desc.json"
                    )
                    async with aiofiles.open(desc_path, "w", encoding="utf-8") as f:
                        await f.write(desc)
                    desc_parts.append(
                        f"  - {img_path}\n    Description: {desc_path}\n    Context: {desc}"
                    )
                msg.text = (
                    f"{msg.text or ''}\n\n[Received images:]\n" + "\n".join(desc_parts)
                ).strip()
            finally:
                _OPENCODE_SESSION.reset(media_token)

    if overwrite is None:
        init = instance.bot.reply if msg.chat.type != "private" else instance.bot.send
        overwrite = await init(msg)
    reply = overwrite
    prev = ""
    # Long-running tools (e.g. opencode sessions) stream a live progress panel
    # that is rendered in the model-text slot below the tool logs.
    # One turn-scoped panel hosting a per-session sub-tracker: consecutive
    # calls on the same session append to the same section instead of each
    # starting a fresh panel that wipes the previous logs, and concurrent
    # sessions keep separate status/link/log sections.
    sink_token = set_progress_sink(_make_progress_sink(instance, reply))
    turn_tracker = TurnTrackerPanel(max_lines=default_max_lines())
    tracker_token = set_turn_tracker(turn_tracker)
    session_token = _OPENCODE_SESSION.set(str(chat_id))
    cancelled = False
    done = False
    try:
        async for agent, step, done, extra in instance.agent.chat(msg):
            if cancel_event.is_set():
                cancelled = True
                break
            if step != prev:
                prev = step
                await instance.bot.edit(
                    reply,
                    step,
                    final=done,
                    agent=agent,
                    model_text=extra.get("model_text", False),
                    tool_block=extra.get("tool_block", False),
                )
                if not done and not extra.get("model_text") and extra.get("tool_ok"):
                    tool = extra.get("tool")
                    if tool and tool in instance.managers:
                        await instance.managers[tool].notify(
                            msg.chat.id, extra.get("output")
                        )
                elif (
                    not done
                    and not extra.get("model_text")
                    and extra.get("tool_ok") is False
                ):
                    await telegram_report_issue(
                        instance,
                        msg,
                        reply,
                        f"{agent} -> Tool error = {extra.get('tool')}",
                    )
            if not done:
                await sleep(0.1)  # No need to spam
            elif extra.get("images"):
                paths = [p for p in extra["images"] if await aiofiles.os.path.exists(p)]
                if paths:
                    await instance.bot.core.send_chat_action(
                        msg.chat.id, "upload_photo"
                    )
                    if len(paths) == 1:
                        async with aiofiles.open(paths[0], "rb") as f:
                            img_bytes = await f.read()
                        await instance.bot.core.send_photo(
                            msg.chat.id,
                            img_bytes,
                            show_caption_above_media=True,
                        )
                    else:
                        for i in range(0, len(paths), 10):
                            batch = paths[i : i + 10]
                            imgs = await gather(*(_read_image(p) for p in batch))
                            media = [
                                InputMediaPhoto(InputFile(BytesIO(b))) for b in imgs
                            ]
                            await instance.bot.core.send_media_group(msg.chat.id, media)
        if cancelled:
            # A superseded turn leaves an explicit marker instead of a frozen
            # live-status panel; the next turn keeps the history.
            with suppress(Exception):
                await instance.bot.edit(reply, "⏹️ Interrompu", final=True)
        # TTS: send audio of the final response if enabled. Only a normal
        # completion has a final response to speak - a cancelled turn does not.
        elif (
            done
            and msg.from_user
            and instance.tts_enabled.get(msg.from_user.id)
            and LLM.pick("tts")
        ):
            instance.log.info(f"[{msg.chat.id}] Generating TTS voice message...")
            await instance.bot.core.send_chat_action(msg.chat.id, "upload_voice")
            recording = await instance.bot.send(msg, "🎙️ I'm recording...")
            adapted = await LLM.tts_adapt(step)
            audio_bytes = await LLM.tts(adapted)
            if not audio_bytes:
                instance.log.warning(
                    f"[{msg.chat.id}] TTS generation returned no audio"
                )
                await instance.bot.send(msg, "🎙️ TTS failed - check logs for details.")
            if audio_bytes:
                # Telegram voice messages require OGG/OPUS
                proc = await create_subprocess_exec(
                    "ffmpeg",
                    "-i",
                    "pipe:0",
                    "-c:a",
                    "libopus",
                    "-f",
                    "ogg",
                    "pipe:1",
                    stdin=PIPE,
                    stdout=PIPE,
                    stderr=DEVNULL,
                )
                ogg, _ = await proc.communicate(audio_bytes)
                voice = ogg if proc.returncode == 0 and ogg else audio_bytes
                await instance.bot.core.send_voice(
                    msg.chat.id, InputFile(BytesIO(voice), file_name="voice.ogg")
                )
                instance.log.info(f"[{msg.chat.id}] TTS voice message sent")
            await instance.bot.delete(recording)
    except Exception as e:
        print_exc()
        await telegram_report_issue(instance, msg, reply, e)
    finally:
        reset_progress_sink(sink_token)
        reset_turn_tracker(tracker_token)
        instance.cancel_events.pop(chat_id, None)
        reset_active_turn_cancel(cancel_token)
        _OPENCODE_SESSION.reset(session_token)
    instance.log.sent(msg, timer)


@handler
async def telegram_voice(instance: AgenticBot, msg: Message) -> None:
    """Handle voice notes, audio files and audio documents.

    Telegram delivers a recording as ``voice``, but the same audio sent as a
    file arrives as ``audio`` (with metadata) or ``document`` (plain file);
    all carry the same content and go through this pipeline.
    """
    if not msg.from_user or not instance.agent.is_allowed(msg.from_user.id):
        return
    reply = None
    session_token = None
    try:
        payload = audio_payload(msg)
        if not payload:
            return
        file_id, duration, mime = payload
        session_token = _OPENCODE_SESSION.set(str(msg.chat.id))
        # Send "I'm listening..." immediately, before download/transcription.
        # The turn itself is queued (no busy rejection - _chat_worker
        # serialises turns per chat).
        init = instance.bot.reply if msg.chat.type != "private" else instance.bot.send
        reply = await init(msg, "🔊 I'm listening...")
        file_info = await instance.bot.core.get_file(file_id)
        audio = await instance.bot.core.download_file(file_info.file_path)
        media = [{"type": "media", "data": audio, "mime_type": mime}]
        main = LLM.pick()
        if can_listen(main):
            msg.media = media  # ty: ignore[missing-attribute]
            msg.text = "🎤 [voice message]"
        else:
            transcription = await _transcribe_voice(audio, duration, mime)
            instance.log.info(
                f"[{msg.chat.id}] Voice note transcribed"
                f" ({duration or '?'}s"
                f" -> {len(transcription)} chars)"
            )
            # Pass the transcript as the message content, without the old
            # "🎤 [voice message]: <text>" framing: that label matches the
            # raw-audio placeholder stored in history (voice used to be sent
            # to an stt-capable main model), and a text-only main model then
            # dismissed the transcript as "not transcribed".
            msg.text = f"🎤 {transcription}" if transcription else "🎤 [voice message]"
        # Replace "I'm listening..." with "I'm thinking..." and set up edit cache
        await instance.bot.edit(reply, instance.bot.waiting, replace=True)
        instance.bot.edit_cache[reply.id] = {  # ty: ignore[missing-attribute]
            "current": 0,
            "content": [instance.bot.waiting],
        }
        # Queue the turn (telegram_chat serialises per chat); pass overwrite so
        # it reuses the "I'm listening..." reply.
        await telegram_chat(instance, msg, overwrite=reply)
    except Exception as e:
        print_exc()
        await telegram_report_issue(instance, msg, reply or msg, e)
    finally:
        if session_token is not None:
            _OPENCODE_SESSION.reset(session_token)


# Media group accumulation: {media_group_id: {"images": [], "msg": Message}}
_media_groups: dict[str, dict[str, Any]] = {}


@handler
async def telegram_image(instance: AgenticBot, msg: Message) -> None:
    """Handle image/photo messages: attach images as media and process through agent."""
    if not msg.from_user or not instance.agent.is_allowed(msg.from_user.id):
        return
    reply = None
    try:
        if not msg.photo:
            return
        is_album = bool(msg.media_group_id)
        if not is_album:
            # Send "I'm analyzing..." immediately, before download
            init = (
                instance.bot.reply if msg.chat.type != "private" else instance.bot.send
            )
            reply = await init(msg, "🔍 I'm analyzing...")
        # Download highest resolution
        photo = msg.photo[-1]
        file_info = await instance.bot.core.get_file(photo.file_id)
        img_bytes = await instance.bot.core.download_file(file_info.file_path)
        img_path = await _save_received_image(img_bytes)

        if is_album:
            # Album: accumulate images, debounce processing
            group_id = msg.media_group_id
            if group_id not in _media_groups:
                _media_groups[group_id] = {"images": [], "msg": msg, "reply": None}
            group = _media_groups[group_id]
            group["images"].append((img_bytes, img_path))
            my_count = len(group["images"])
            # First callback of the group sends "I'm analyzing..." once,
            # before the remaining images are debounced.
            if group["reply"] is None:
                init = (
                    instance.bot.reply
                    if msg.chat.type != "private"
                    else instance.bot.send
                )
                group["reply"] = await init(msg, "🔍 I'm analyzing...")
            # Wait briefly for more images in this group
            await sleep(1.0)
            # Only the last callback to arrive processes the group
            current = _media_groups.get(group_id)
            if not current or len(current["images"]) != my_count:
                return  # A newer callback arrived, let it handle processing
            data = _media_groups.pop(group_id)
            images = data["images"]
            album_msg = data["msg"]
            reply = data["reply"]
        else:
            images = [(img_bytes, img_path)]
            album_msg = msg

        caption = (album_msg.caption or "").strip()
        if caption:
            # Caption present: queue the turn. _chat_worker serialises turns
            # per chat, so there is no rejection/busy check to do here.
            instance.pending_media.setdefault(album_msg.chat.id, []).extend(images)
            album_msg.text = caption
            # Replace "I'm analyzing..." with "I'm thinking..." and set up edit cache
            await instance.bot.edit(reply, instance.bot.waiting, replace=True)
            if reply is not None:
                instance.bot.edit_cache[reply.id] = {  # ty: ignore[missing-attribute]
                    "current": 0,
                    "content": [instance.bot.waiting],
                }
            # Queue the turn; pass overwrite so telegram_chat reuses our reply.
            await telegram_chat(instance, album_msg, overwrite=reply)
        else:
            # No caption: store as pending, wait for next text/voice
            instance.pending_media.setdefault(album_msg.chat.id, []).extend(images)
            timer = instance.log.received(album_msg)
            await instance.bot.edit(
                reply,
                "📷 Got it! Send a text or voice message with your instruction.",
                replace=True,
            )
            instance.log.sent(album_msg, timer)
    except Exception as e:
        if msg.media_group_id and msg.media_group_id in _media_groups:
            _media_groups.pop(msg.media_group_id, None)
        print_exc()
        await telegram_report_issue(instance, msg, reply or msg, e)
