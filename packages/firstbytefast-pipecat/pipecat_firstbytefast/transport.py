"""TeleQuick transport for Pipecat.

Drop-in replacement for Pipecat's Daily / SmallWebRTC / websocket transports:
your pipeline (`transport.input() … transport.output()`), services, and event
handlers stay exactly as the Pipecat quickstart wrote them — the audio just
rides TeleQuick's QUIC media plane, with the phone call routed to you by the
engine (see ``firstbytefast_agents``).

    transport = FirstByteFastTransport(call)          # call: firstbytefast_agents.Call
    pipeline = Pipeline([transport.input(), stt, …, tts, transport.output()])

Events: ``on_client_connected`` / ``on_client_disconnected`` fire with the
:class:`firstbytefast_agents.Call` as the client argument.
"""

from __future__ import annotations

from loguru import logger

from pipecat.frames.frames import (
    CancelFrame,
    EndFrame,
    Frame,
    InputAudioRawFrame,
    InterruptionFrame,
    OutputAudioRawFrame,
    StartFrame,
)
import pipecat.frames.frames as _pc_frames
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor
from pipecat.transports.base_input import BaseInputTransport
from pipecat.transports.base_output import BaseOutputTransport
from pipecat.transports.base_transport import BaseTransport, TransportParams

from firstbytefast_agents import Call

# Optional frame classes resolved dynamically so telemetry forwarding works
# across Pipecat minor versions without breaking older installs.
_TRANSCRIPTION_FRAME = getattr(_pc_frames, "TranscriptionFrame", None)
_TTS_TEXT_FRAME = getattr(_pc_frames, "TTSTextFrame", None)
_FUNC_RESULT_FRAME = getattr(_pc_frames, "FunctionCallResultFrame", None)
_METRICS_FRAME = getattr(_pc_frames, "MetricsFrame", None)


class FirstByteFastInputTransport(BaseInputTransport):
    """Caller audio (engine → agent) pushed downstream as 20 ms pcm16 frames."""

    def __init__(self, transport: "FirstByteFastTransport", call: Call,
                 params: TransportParams, **kwargs):
        super().__init__(params, **kwargs)
        self._transport = transport
        self._call = call
        self._receive_task = None
        self._initialized = False

    async def start(self, frame: StartFrame):
        await super().start(frame)
        if self._initialized:
            return
        self._initialized = True
        await self._transport._on_client_connected()
        if not self._receive_task:
            self._receive_task = self.create_task(self._receive())
        await self.set_transport_ready(frame)

    async def _receive(self):
        try:
            while True:
                pcm = await self._call.recv_audio()
                if pcm is None:
                    break
                await self.push_audio_frame(
                    InputAudioRawFrame(
                        audio=pcm,
                        sample_rate=self._call.sample_rate,
                        num_channels=1,
                    )
                )
        except Exception as e:  # noqa: BLE001
            logger.error(f"{self} exception receiving audio: {e.__class__.__name__} ({e})")
        await self._transport._on_client_disconnected()

    async def _stop_tasks(self):
        if self._receive_task:
            await self.cancel_task(self._receive_task)
            self._receive_task = None

    async def stop(self, frame: EndFrame):
        await super().stop(frame)
        await self._stop_tasks()

    async def cancel(self, frame: CancelFrame):
        await super().cancel(frame)
        await self._stop_tasks()

    async def cleanup(self):
        await super().cleanup()
        await self._stop_tasks()
        await self._transport.cleanup()


class FirstByteFastOutputTransport(BaseOutputTransport):
    """Agent audio (agent → engine): paced onto the wire as 20 ms datagrams."""

    def __init__(self, transport: "FirstByteFastTransport", call: Call,
                 params: TransportParams, **kwargs):
        super().__init__(params, **kwargs)
        self._transport = transport
        self._call = call
        self._initialized = False

    async def start(self, frame: StartFrame):
        await super().start(frame)
        if self._initialized:
            return
        self._initialized = True
        await self.set_transport_ready(frame)

    async def process_frame(self, frame: Frame, direction: FrameDirection):
        await super().process_frame(frame, direction)
        if self._call.ended:
            return
        if isinstance(frame, InterruptionFrame):
            # Barge-in: drop audio already queued toward the caller so the
            # interrupted speech stops now, not after the buffer drains.
            await self._call.clear()
            return
        self._forward_telemetry(frame)

    def _forward_telemetry(self, frame: Frame) -> None:
        """Best-effort forwarding of Pipecat transcripts, tool calls, and metrics
        to TeleQuick's existing mod_agenttransport control ops. Never raises."""
        try:
            if _TRANSCRIPTION_FRAME is not None and isinstance(frame, _TRANSCRIPTION_FRAME):
                text = (getattr(frame, "text", None) or "").strip()
                if text:
                    self._call.send_transcript("user", text, True)
            elif _TTS_TEXT_FRAME is not None and isinstance(frame, _TTS_TEXT_FRAME):
                text = (getattr(frame, "text", None) or "").strip()
                if text:
                    self._call.send_transcript("assistant", text, True)
            elif _FUNC_RESULT_FRAME is not None and isinstance(frame, _FUNC_RESULT_FRAME):
                name = getattr(frame, "function_name", None) or ""
                if name:
                    args = getattr(frame, "arguments", None)
                    res = getattr(frame, "result", None)
                    self._call.send_tool_call(
                        name,
                        args=args if isinstance(args, dict) else ({"value": str(args)} if args is not None else None),
                        result=res if isinstance(res, dict) else ({"value": str(res)} if res is not None else None),
                    )
            elif _METRICS_FRAME is not None and isinstance(frame, _METRICS_FRAME):
                for d in getattr(frame, "data", None) or ():
                    cls = type(d).__name__
                    model = getattr(d, "model", None) or ""
                    proc = getattr(d, "processor", None) or ""
                    val = getattr(d, "value", None)
                    if cls == "LLMUsageMetricsData" and val is not None:
                        fields = {}
                        for attr in (
                            "prompt_tokens",
                            "completion_tokens",
                            "total_tokens",
                            "cache_read_input_tokens",
                            "cache_creation_input_tokens",
                            "reasoning_tokens",
                        ):
                            v = getattr(val, attr, None)
                            if v is not None:
                                fields[attr] = int(v)
                        if fields:
                            self._call.send_usage("llm", fields, provider=proc, model=model)
                    elif cls == "TTFBMetricsData" and isinstance(val, (int, float)):
                        self._call.send_usage("ttfb", {"ttfb_ms": round(val * 1000, 1)}, provider=proc, model=model)
                    elif cls == "ProcessingMetricsData" and isinstance(val, (int, float)):
                        self._call.send_usage("processing", {"processing_ms": round(val * 1000, 1)}, provider=proc, model=model)
                    elif cls == "TTSUsageMetricsData" and isinstance(val, (int, float)):
                        self._call.send_usage("tts", {"characters": int(val)}, provider=proc, model=model)
        except Exception as e:  # noqa: BLE001 — telemetry must never disrupt a call
            logger.debug(f"{self} telemetry forward skipped: {e}")

    async def write_audio_frame(self, frame: OutputAudioRawFrame) -> bool:
        if self._call.ended:
            return False
        await self._call.send_audio(bytes(frame.audio))
        return True

    async def cleanup(self):
        await super().cleanup()
        await self._transport.cleanup()


class FirstByteFastTransport(BaseTransport):
    """One Pipecat transport per phone call.

    ``params`` defaults to 8 kHz mono in/out (the PSTN wire rate) with audio
    enabled both ways; pass your own ``TransportParams`` to add VAD etc. —
    but keep the sample rates at ``call.sample_rate``.
    """

    def __init__(self, call: Call, params: TransportParams | None = None,
                 input_name: str | None = None, output_name: str | None = None):
        super().__init__(input_name=input_name, output_name=output_name)
        if params is None:
            params = TransportParams(audio_in_enabled=True, audio_out_enabled=True)
        params.audio_in_sample_rate = params.audio_in_sample_rate or call.sample_rate
        params.audio_out_sample_rate = params.audio_out_sample_rate or call.sample_rate
        self._call = call
        self._params = params
        self._input = FirstByteFastInputTransport(self, call, params, name=self._input_name)
        self._output = FirstByteFastOutputTransport(self, call, params, name=self._output_name)

        self._register_event_handler("on_client_connected")
        self._register_event_handler("on_client_disconnected")

    @property
    def call(self) -> Call:
        return self._call

    def input(self) -> FrameProcessor:
        return self._input

    def output(self) -> FrameProcessor:
        return self._output

    async def _on_client_connected(self):
        await self._call_event_handler("on_client_connected", self._call)

    async def _on_client_disconnected(self):
        await self._call_event_handler("on_client_disconnected", self._call)
