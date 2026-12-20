"""The OpenAI Agents SDK runtime the graph walk's model loops run on.

The walker (``walker/sdk.py``) and the Writer (``walker/writer.py``) are agent
loops on the SDK. This module configures the SDK once per process, gives each
event loop a client of its own for the configured gateway (``_model``), and
wraps that client's transport: every completion is issued as a stream and
folded back, calls are paced, transient gateway errors are retried, a model
that is not being served falls back to the next one, and a run's deadline
(``set_run_deadline``) stops retries that could not finish in time.
"""
import asyncio
import contextvars
import logging
import os
import re
import threading
import time
import weakref

from agents import (
    OpenAIChatCompletionsModel, set_default_openai_api, set_tracing_disabled,
)
import httpx
# openai 3.x moved its HTTP transport off `httpx` onto `httpx2`, a SEPARATE
# distribution whose exception tree is unrelated: issubclass(httpx2.HTTPError,
# httpx.HTTPError) is False. openai wraps only the INITIAL request, so a
# connection dropped -- or a read that times out between tokens -- while
# ITERATING a completion stream still surfaces as a raw transport error, and
# that is the case the retry shim below exists for. Catching `httpx.HTTPError`
# alone leaves the shim dead on openai 3.x, silently: an isinstance() that
# stops matching logs nothing, so a fault that used to cost one 2 s retry ends
# the whole run instead. Bind the module once here, and list both names, so
# this works on either SDK generation and the three uses cannot drift apart.
try:                                    # openai >= 3
    import httpx2 as _transport
except ImportError:                     # openai 2.x
    _transport = httpx
_TRANSPORT_ERRORS = ((httpx.HTTPError,) if _transport is httpx
                     else (httpx.HTTPError, _transport.HTTPError))
from openai import AsyncOpenAI
from openai.types.chat import ChatCompletion

from src.classes.AIInterpret import model_fallback
from src.classes.AIInterpret import pacing
from src.conf.serverconf import AI_LLM_PROVIDER, AI_PROVIDERS

logger = logging.getLogger(__name__)

# Every chat completion is issued as a stream and folded back into a
# ChatCompletion for the SDK (see _stream_to_completion). Measured on the CSIC
# gateway 2026-08-17: a non-streamed generation has ~120 s per attempt before
# the gateway abandons it (14k tokens: HTTP 200 after 477 s = four attempts;
# the citation top-up of a 105-pathway report: HTTP 408 after 489 s, three
# times over), while a streamed 25k-token generation completed in 203 s --
# the budget is per read, not per response. Set AI_SDK_STREAM=0 only for a
# provider that cannot stream chat completions.
SDK_STREAM = os.getenv("AI_SDK_STREAM", "1") != "0"
# httpx read timeout, per read: with streaming that is "no token for this
# long", not "the whole answer in this long". Generous, because a large prompt
# queues behind other work before its first token; a stalled stream still
# surfaces as APITimeoutError and gets the shim's retry.
SDK_HTTP_READ_TIMEOUT = float(os.getenv("AI_SDK_HTTP_READ_TIMEOUT", "180"))
# The run's own deadline, visible to the transport. Every phase-level guard in
# this file bounds the work it starts, but the retry shim underneath them had a
# budget of its own -- 4 attempts x a 180 s read timeout, 8 when throttled --
# and no idea when the run was due. A single Lead call spent 1604 s that way,
# without issuing one tool call, and the run finished at 1722 s against a 600 s
# ceiling. A ContextVar because it is per-run and inherited by every task the
# run spawns, where a module global would leak between concurrent jobs.
_RUN_DEADLINE = contextvars.ContextVar("ai_run_deadline", default=None)
# Below this there is no point starting another attempt: it cannot return
# anything the caller will still be alive to use.
RETRY_MIN_ATTEMPT_SECONDS = float(os.getenv("AI_RETRY_MIN_ATTEMPT", "20"))


def set_run_deadline(when):
    """Arm the transport's deadline for this run. `when` is an epoch time."""
    _RUN_DEADLINE.set(when)


def _run_seconds_left():
    """Seconds until the run is due, or None when no deadline is armed."""
    when = _RUN_DEADLINE.get()
    return None if when is None else when - time.time()

_sdk_configured = False
_CONFIGURE_LOCK = threading.Lock()
# One client, and the model object bound to it, per event loop. httpx's async
# pool binds a connection to the loop that opened it, and every walk runs in a
# loop of its own (parallel.run_pipeline) on its own queue worker thread, up
# to AI_WALK_MAX_ACTIVE of them in one uWSGI process. A single process-wide
# client handed walk B a connection walk A's loop had opened; when A finished
# and closed its loop, B died on "RuntimeError: Event loop is closed" --
# paintomics.org 26-27 Oct 2026, three times, and job vRmKBo4E60 stored "The
# AI service failed before the walk took a step". Keyed weakly so a loop that
# is gone takes its entry with it and a closed loop's client can never be
# handed to another loop; release_loop_client closes it explicitly first, and
# _model forgets every closed loop's entry, which the weak key alone cannot
# (_forget_closed_loops).
_LOOP_MODELS = weakref.WeakKeyDictionary()
# Models whose backend rejects tool_choice="required" (e.g. CSIC's vLLM for
# DeepSeek-V4.1-Flash-1214 answers a "required" turn with a mid-stream
# Hosted_vllmException 500 while "auto" works cleanly). Optimistic until
# proven: the first failed "required" call probes the same model once with
# "auto", and only if "auto" answers is (api_base, model) remembered here so
# every later turn skips the 500.
_REQUIRED_TOOL_UNSUPPORTED = set()
_REQUIRED_TOOL_LOCK = threading.Lock()
_LOOP_MODELS_LOCK = threading.Lock()


class _EmptyStream(Exception):
    """The gateway closed a completion stream without a single choice."""


# Lengths of answers the model cut off at its token limit, this process: the
# log says which call ran out, this says how many did.
_TRUNCATIONS = []


async def _stream_to_completion(stream):
    """Fold a chat-completion chunk stream into one ChatCompletion.

    The SDK's non-streaming path calls ``create(stream=False)`` and reads a
    ``ChatCompletion``. We issue the request as a stream instead (see
    SDK_STREAM for why) and rebuild the object it expects: content deltas
    concatenate, tool-call deltas join by ``index`` (name and id arrive in the
    first fragment, arguments trickle in over the rest), the last non-null
    ``finish_reason`` wins, and ``usage`` is whatever the final chunk carried
    (vLLM sends it only when ``stream_options.include_usage`` is set).

    Provider-specific delta fields the SDK does not read (DeepSeek's
    ``reasoning_content``, for one) are dropped here on purpose.
    """
    content = []
    role = None
    refusal = []
    tool_calls = {}          # index -> {"id", "type", "name", "arguments"}
    finish_reason = None
    usage = None
    meta = {}
    saw_choice = False
    try:
        async for chunk in stream:
            if not meta:
                meta = {"id": chunk.id, "created": chunk.created,
                        "model": chunk.model,
                        "system_fingerprint": getattr(chunk, "system_fingerprint", None)}
            if getattr(chunk, "usage", None) is not None:
                usage = chunk.usage
            for choice in (chunk.choices or []):
                saw_choice = True
                delta = choice.delta
                if delta is None:
                    continue
                if delta.role:
                    role = delta.role
                if delta.content:
                    content.append(delta.content)
                if getattr(delta, "refusal", None):
                    refusal.append(delta.refusal)
                for tc in (delta.tool_calls or []):
                    slot = tool_calls.setdefault(tc.index, {
                        "id": None, "type": "function", "name": "", "arguments": ""})
                    if tc.id:
                        slot["id"] = tc.id
                    if tc.type:
                        slot["type"] = tc.type
                    fn = tc.function
                    if fn is not None:
                        if fn.name:
                            slot["name"] += fn.name
                        if fn.arguments:
                            slot["arguments"] += fn.arguments
                if choice.finish_reason:
                    finish_reason = choice.finish_reason
    finally:
        close = getattr(stream, "close", None)
        if close is not None:
            try:
                await close()
            except Exception:
                pass
    if not saw_choice:
        raise _EmptyStream("completion stream ended without any choice")

    message = {"role": role or "assistant",
               "content": "".join(content) if content else None,
               "refusal": "".join(refusal) if refusal else None}
    if tool_calls:
        message["tool_calls"] = [
            {"id": slot["id"] or "call_%d" % idx, "type": slot["type"] or "function",
             "function": {"name": slot["name"], "arguments": slot["arguments"]}}
            for idx, slot in sorted(tool_calls.items())]
    if finish_reason is None:
        # vLLM always closes with one; a provider that does not has still
        # answered, so record the answer rather than discard it.
        finish_reason = "tool_calls" if tool_calls else "stop"
        logger.warning("completion stream ended without finish_reason; assuming %s",
                       finish_reason)
    elif finish_reason == "length":
        # The model ran out of output budget mid-sentence and the partial text
        # ships as if it were finished. That is how a stored report ends on the
        # bare heading "### 4." with no Limitations section after it: the last
        # section is simply where the tokens ran out, and nothing anywhere said
        # so. Counted so a truncated interpretation can be told from a short one.
        _TRUNCATIONS.append(len("".join(content)))
        logger.warning("[AI] completion TRUNCATED at the token limit after %d "
                       "characters; the tail of this answer is missing",
                       len("".join(content)))
    payload = {
        "id": meta.get("id") or "chatcmpl-stream",
        "object": "chat.completion",
        "created": meta.get("created") or int(time.time()),
        "model": meta.get("model") or "",
        "system_fingerprint": meta.get("system_fingerprint"),
        "choices": [{"index": 0, "finish_reason": finish_reason,
                     "message": message, "logprobs": None}],
        "usage": usage.model_dump() if usage is not None else None,
    }
    return ChatCompletion.model_validate(payload)


# The model's context window, input and output together. Every model the CSIC
# gateway serves (default/llm and the DeepSeek snapshot alike) has 262,144.
# The alias can be repointed to another model; AI_CONTEXT_WINDOW_TOKENS says
# its window, and a value that is no number keeps the default.
try:
    CONTEXT_WINDOW_TOKENS = int(os.getenv("AI_CONTEXT_WINDOW_TOKENS") or 262144)
except ValueError:
    CONTEXT_WINDOW_TOKENS = 262144
# A request this full of the window is logged as a warning: the next few turns
# of a tool loop are what push it over.
CONTEXT_WARN_SHARE = 0.8


def _agent_label(messages):
    """Which agent sent this request, from its instructions ("You are a
    Writer of ..." -> "Writer"; otherwise their first four words)."""
    system = next((m.get("content") for m in messages
                   if isinstance(m, dict) and m.get("role") == "system"), None)
    if not isinstance(system, str) or not system.strip():
        return "?"
    match = re.match(r"You are (?:a|an|the) (\w+)", system)
    return match.group(1) if match else " ".join(system.split()[:4])


def _log_context(kwargs, completion):
    """One line per completion: the agent, its turn, how much of the context
    window the request filled, and what the model answered with.

    A tool loop resends its whole history every turn, so the prompt grows
    turn by turn; this is the record of that growth over a run's lifetime,
    and the place a loop that spins (the same tool, turn after turn) or a
    context that nears the window shows first.
    """
    usage = getattr(completion, "usage", None)
    choices = getattr(completion, "choices", None)
    if usage is None or not choices:
        return
    messages = kwargs.get("messages") or []
    turn = 1 + sum(1 for m in messages if isinstance(m, dict) and m.get("role") == "assistant")
    prompt = usage.prompt_tokens or 0
    share = prompt / CONTEXT_WINDOW_TOKENS if CONTEXT_WINDOW_TOKENS else 0.0
    message = choices[0].message
    tools = [tc.function.name for tc in (message.tool_calls or []) if tc.function is not None]
    answer = ("tools " + ", ".join(tools)) if tools else ("%d chars of text" % len(message.content or ""))
    level = logging.WARNING if share >= CONTEXT_WARN_SHARE else logging.INFO
    logger.log(level, "[AI context] %s turn %d: prompt %d tokens (%.1f%% of %d), answer %d tokens, "
               "%s, model %s", _agent_label(messages), turn, prompt, 100 * share,
               CONTEXT_WINDOW_TOKENS, usage.completion_tokens or 0, answer,
               getattr(completion, "model", "") or kwargs.get("model"))


# The transport's settings, logged once per process when the SDK is configured.
_ATTEMPTS = 4  # one call plus three retries
# 429 has a policy of its own. A throttled request answers instantly and
# costs nothing to retry, where a 408 already cost minutes on the wire; and
# with the client's own retries off (max_retries=0) this shim is all that
# stands between a 60 rpm key and a verification phase that fans out 28
# citations at once. Four quick tries there redacted citations the gateway
# had merely throttled (live run 11n0VMC305). Retry-After is honoured when
# the gateway sends it; otherwise the wait grows to a 30 s cap.
_RATE_ATTEMPTS = 8


def configure_sdk():
    """Set the SDK's process-wide state once: the chat-completions API and no
    tracing. Idempotent and thread-safe.

    No default client is set (set_default_openai_client): it is process-global
    in the SDK and a client is per event loop here (see _LOOP_MODELS), so every
    agent is handed its loop's model object by _model() instead.
    """
    global _sdk_configured
    with _CONFIGURE_LOCK:
        if _sdk_configured:
            return
        logger.info("Agents SDK transport armed: pacing %s, streaming %s, "
                    "retry x%d on 5xx/timeouts and x%d on 429, read timeout %ss",
                    pacing.describe(), "on" if SDK_STREAM else "off",
                    _ATTEMPTS - 1, _RATE_ATTEMPTS - 1, SDK_HTTP_READ_TIMEOUT)
        # chat_completions, not the Responses API: the CSIC gateway is vLLM, which
        # speaks /chat/completions only.
        set_default_openai_api("chat_completions")
        set_tracing_disabled(True)  # never ship job data to OpenAI's trace backend
        _sdk_configured = True
        provider = AI_PROVIDERS[AI_LLM_PROVIDER]
        logger.info("Agents SDK configured: provider=%s model=%s fallbacks=%s",
                    AI_LLM_PROVIDER, provider["model"],
                    model_fallback.candidates(provider, AI_LLM_PROVIDER)[1:] or "none")


def _build_client():
    """A new AsyncOpenAI client for the configured gateway, with the retry and
    pacing shim on its ``create``. Holds nothing bound to a loop until it is
    first used, so a test can build one and drive the shim directly."""
    configure_sdk()
    provider = AI_PROVIDERS[AI_LLM_PROVIDER]
    # max_retries=0: the shim below is the ONE retry policy. The client's own
    # default (2) stacked under the shim's 4 attempts turned a single 408 --
    # eight minutes each on this gateway -- into twelve of them, and that is
    # how two live runs spent 90+ minutes inside one citation top-up.
    # The read timeout is per read: with streaming (SDK_STREAM) it bounds the
    # silence between tokens, and a stalled request surfaces as
    # APITimeoutError instead of holding the phase open.
    client = AsyncOpenAI(
        base_url=provider["api_base"], api_key=provider["api_key"],
        max_retries=0,
        timeout=_transport.Timeout(connect=30.0, read=SDK_HTTP_READ_TIMEOUT,
                                   write=60.0, pool=30.0))

    completions = client.chat.completions
    completions._pa_orig_create = completions.create

    # One shim for pacing AND resilience: the CSIC gateway answers with bare
    # 500s ("connection reset by peer" from the vLLM behind litellm) during
    # load spikes, and a transient 500 must cost a retry, not the whole run --
    # LLMClient already behaves this way; the SDK transport has to match.
    import openai as _oai

    # 408 Request Timeout arrives as a bare APIStatusError (no dedicated
    # subclass); the gateway answers with it when a long tool-loop turn
    # outlives its upstream budget, and it is exactly as transient as a 5xx.
    _RETRY_STATUSES = {408, 409}

    def _is_stream_server_error(e):
        """A mid-stream SSE error chunk (HTTP 200 followed by data: {"error":
        {"code": "500", "type": "internal_server_error", ...}}) surfaces as a
        bare openai.APIError, not InternalServerError."""
        if type(e) is not _oai.APIError:
            return False
        code = str(getattr(e, "code", "") or "")
        etype = str(getattr(e, "type", "") or "").lower()
        if code.startswith("5") or "server_error" in etype:
            return True
        body = getattr(e, "body", None)
        if isinstance(body, dict):
            bcode = str(body.get("code") or "")
            btype = str(body.get("type") or "").lower()
            if bcode.startswith("5") or "server_error" in btype:
                return True
        return "internalservererror" in str(e).lower()

    def _required_tool_rejected(e, sent):
        """True when a tool_choice='required' call failed in a way that could
        mean the backend does not implement 'required' (5xx, mid-stream 500, or
        a 400 naming tool_choice -- never an unknown model name or 429)."""
        if sent.get("tool_choice") != "required":
            return False
        if model_fallback.is_unknown_model_error(e):
            return False
        if isinstance(e, _oai.InternalServerError) or _is_stream_server_error(e):
            return True
        if isinstance(e, _oai.BadRequestError) and "tool_choice" in str(e).lower():
            return True
        return False

    def _transient(e):
        if isinstance(e, (_oai.InternalServerError, _oai.APIConnectionError,
                          _oai.APITimeoutError, _oai.RateLimitError)):
            return True
        if _is_stream_server_error(e):
            return True
        if isinstance(e, _TRANSPORT_ERRORS + (_EmptyStream,)):
            # Raised while *iterating* a stream (openai wraps only the initial
            # request): a dropped connection, a read timeout between tokens,
            # or a stream that closed empty. All as transient as a 5xx.
            return True
        return (isinstance(e, _oai.APIStatusError)
                and getattr(e, "status_code", None) in _RETRY_STATUSES)

    def _retry_after(e):
        response = getattr(e, "response", None)
        headers = getattr(response, "headers", None)
        value = headers.get("retry-after") if headers else None
        try:
            return float(value) if value else None
        except (TypeError, ValueError):
            return None

    async def _issue(*args, **kwargs):
        # A caller that streams for itself (Runner.run_streamed) gets the raw
        # stream; every other call is issued as a stream and folded, because
        # on this gateway a non-streamed answer has ~120 s per attempt and a
        # streamed one has that per token.
        orig = completions._pa_orig_create
        if kwargs.get("stream") is True or not SDK_STREAM:
            return await orig(*args, **kwargs)
        kwargs = dict(kwargs, stream=True,
                      stream_options={"include_usage": True})
        stream = await orig(*args, **kwargs)
        pacing.learn(api_base, getattr(getattr(stream, "response", None), "headers", None))
        return await _stream_to_completion(stream)

    # The model ladder (see model_fallback). The SDK passes the model by
    # keyword on every create, so routing around a model that is not being
    # served is one kwarg -- and the completion carries the model that
    # answered, so the report says which one wrote it.
    api_base = provider["api_base"]
    ladder = model_fallback.candidates(provider, AI_LLM_PROVIDER)

    def _route(kwargs):
        """A model in cooldown is replaced before the call goes out, and a
        model already known to reject tool_choice='required' asks 'auto'."""
        asked = kwargs.get("model")
        out = kwargs
        if asked in ladder:
            head = model_fallback.ordered(api_base, ladder)[0]
            if head != asked:
                out = dict(out, model=head)
        if out.get("tool_choice") == "required":
            with _REQUIRED_TOOL_LOCK:
                unsupported = (api_base, out.get("model")) in _REQUIRED_TOOL_UNSUPPORTED
            if unsupported:
                out = dict(out, tool_choice="auto")
        return out

    async def _wait_for_slot():
        """Wait for this gateway's next request slot, shared with LLMClient
        (pacing.py); looked up per attempt, so a limit learned from the gateway
        after this client was built applies to it too. A wait that would leave
        the run under RETRY_MIN_ATTEMPT_SECONDS -- the least an attempt needs,
        the floor the retries below obey -- hands the slot back and fails the
        call as a timeout, instead of sleeping into the deadline and posting
        an attempt nobody will be there to read. A cancelled wait hands its
        slot back too (Pacer.wait)."""
        pacer = pacing.pacer_for(api_base)
        if pacer is None:
            return
        left = _run_seconds_left()
        if await pacer.wait(left, RETRY_MIN_ATTEMPT_SECONDS):
            return
        logger.warning("SDK transport not sending: the gateway's rate limit queued the call past the run's "
                       "deadline (%.0fs left, an attempt needs %.0fs)", left, RETRY_MIN_ATTEMPT_SECONDS)
        raise _oai.APITimeoutError(request=_transport.Request("POST", "%s/chat/completions" % api_base))

    async def _paced_create(*args, **kwargs):
        attempt = 0
        while True:
            # One slot per attempt, taken right before it is sent: a retry's
            # backoff (below) is slept holding none, so a retry never holds
            # two, and one the deadline refuses never takes one.
            await _wait_for_slot()
            sent = _route(kwargs)
            try:
                result = await _issue(*args, **sent)
                model_fallback.mark_up(api_base, sent.get("model"))
                if isinstance(result, ChatCompletion):
                    try:
                        _log_context(sent, result)
                    except Exception:                         # noqa: BLE001
                        # A log line must never fail a completion that arrived.
                        logger.debug("[AI context] could not log this completion", exc_info=True)
                return result
            except asyncio.CancelledError:
                # Never retry a cancellation. httpx maps some cancellations
                # during a stream read onto its own error types, and the
                # transient test below would answer True for those -- turning
                # "the run is over" into "sleep, then try again".
                raise
            except (_oai.APIError, *_TRANSPORT_ERRORS, _EmptyStream) as e:
                pacing.learn(api_base, getattr(getattr(e, "response", None), "headers", None))
                # A backend that rejects tool_choice="required" (e.g. CSIC's
                # vLLM for DeepSeek-V4.1-Flash-1214 returns mid-stream 500):
                # probe once with "auto" on the SAME model before blaming the
                # model or falling back. Only if "auto" succeeds is this model
                # remembered so later turns skip the 500; if "auto" also fails,
                # the original error goes through retry / model fallback below.
                if _required_tool_rejected(e, sent):
                    try:
                        await _wait_for_slot()
                        auto_sent = dict(sent, tool_choice="auto")
                        result = await _issue(*args, **auto_sent)
                    except asyncio.CancelledError:
                        raise
                    except Exception:                                 # noqa: BLE001
                        pass
                    else:
                        with _REQUIRED_TOOL_LOCK:
                            _REQUIRED_TOOL_UNSUPPORTED.add((api_base, sent.get("model")))
                        logger.warning(
                            "SDK transport: %s at %s rejected tool_choice='required' (%s); "
                            "using tool_choice='auto' for this model for the rest of this process",
                            sent.get("model"), api_base, type(e).__name__)
                        model_fallback.mark_up(api_base, sent.get("model"))
                        if isinstance(result, ChatCompletion):
                            try:
                                _log_context(auto_sent, result)
                            except Exception:                         # noqa: BLE001
                                logger.debug("[AI context] could not log this completion", exc_info=True)
                        return result
                # A retired/unknown model name (LiteLLM HTTP 400 "Invalid model
                # name" or HTTP 404): never retry the same model; switch rung.
                if isinstance(e, _oai.NotFoundError) or model_fallback.is_unknown_model_error(e):
                    if sent.get("model") in ladder:
                        model_fallback.mark_down(api_base, sent.get("model"), e)
                        alternatives = [m for m in ladder
                                        if not model_fallback.is_down(api_base, m)]
                        if alternatives:
                            logger.warning("SDK transport switching model %s -> %s after %s (model not served)",
                                           sent.get("model"), alternatives[0], type(e).__name__)
                            kwargs = dict(kwargs, model=alternatives[0])
                            continue
                    raise
                if not _transient(e):
                    raise
                attempt += 1
                throttled = isinstance(e, _oai.RateLimitError)
                limit = _RATE_ATTEMPTS if throttled else _ATTEMPTS
                status = getattr(e, "status_code", None)
                # A model that is not being served: the next rung, now, with
                # no wait -- a different model is not a retry of the same one.
                # Throttling is the key's, not the model's, so 429 stays put.
                if not throttled and sent.get("model") in ladder and attempt < limit:
                    model_fallback.mark_down(api_base, sent.get("model"), e)
                    alternatives = [m for m in ladder
                                    if not model_fallback.is_down(api_base, m)]
                    if alternatives:
                        logger.warning("SDK transport switching model %s -> %s after %s%s",
                                       sent.get("model"), alternatives[0],
                                       type(e).__name__, " %s" % status if status else "")
                        kwargs = dict(kwargs, model=alternatives[0])
                        continue
                if attempt >= limit:
                    logger.warning("SDK transport giving up after %d attempts (%s%s)",
                                   attempt, type(e).__name__,
                                   " %s" % status if status else "")
                    raise
                if throttled:
                    delay = _retry_after(e) or min(3.0 * 2 ** (attempt - 1), 30.0)
                else:
                    delay = min(2 ** (attempt - 1) * 2, 15)
                left = _run_seconds_left()
                if left is not None and left < delay + RETRY_MIN_ATTEMPT_SECONDS:
                    logger.warning("SDK transport stopping after %d attempt(s) "
                                   "(%s%s): %.0fs left of the run, an attempt "
                                   "needs %.0fs", attempt, type(e).__name__,
                                   " %s" % status if status else "", left,
                                   delay + RETRY_MIN_ATTEMPT_SECONDS)
                    raise
                logger.warning("SDK transport retry %d/%d after %s%s (waiting %.0fs)",
                               attempt, limit - 1, type(e).__name__,
                               " %s" % status if status else "", delay)
                await asyncio.sleep(delay)

    # The original stays reachable as _pa_orig_create: tests substitute it,
    # and a provider that cannot stream is pointed back at it by AI_SDK_STREAM=0.
    completions.create = _paced_create
    return client


def _forget_closed_loops():
    """Drop the entries of loops already closed; the caller holds the lock.

    The weak key alone does not free them: the value (model -> AsyncOpenAI ->
    httpx pool -> its connections) can reference the loop it is keyed by, so a
    loop that never went through release_loop_client -- asyncio.run in a
    harness or a test, a release that raised -- stays reachable through its
    own entry and is never collected. A closed loop can run nothing, so its
    client cannot be closed here either; dropping it lets both go."""
    for loop in [loop for loop in list(_LOOP_MODELS.keys()) if loop.is_closed()]:
        _LOOP_MODELS.pop(loop, None)


def _model():
    """The model object for the event loop that is running now.

    Built on first use in that loop: a client of its own (_build_client) and
    the model bound to it, so no two loops ever share a pooled connection.

    Passing the model as a *string* routes through the SDK's MultiProvider,
    which splits on "/" and reads the left side as a provider prefix. Every
    CSIC model id contains a slash ("default/llm", "deepseek-ai/…"), so that
    path dies with UserError: Unknown prefix: default. Handing the
    SDK a concrete model object bypasses provider resolution entirely.
    """
    loop = asyncio.get_running_loop()   # RuntimeError outside a loop, on purpose
    with _LOOP_MODELS_LOCK:
        _forget_closed_loops()
        model = _LOOP_MODELS.get(loop)
        if model is None:
            provider = AI_PROVIDERS[AI_LLM_PROVIDER]
            model = OpenAIChatCompletionsModel(model=provider["model"],
                                               openai_client=_build_client())
            _LOOP_MODELS[loop] = model
    return model


async def release_loop_client():
    """Close the running loop's client, while the loop can still run the close.

    Called by whoever owns the loop just before closing it (parallel.run_pipeline).
    Its pooled connections are shut down inside the loop that opened them,
    instead of being collected later from a loop that is already closed; the
    weak key drops the entry anyway, this only makes the release prompt.
    """
    loop = asyncio.get_running_loop()
    with _LOOP_MODELS_LOCK:
        model = _LOOP_MODELS.pop(loop, None)
    if model is None:
        return
    try:
        await model._client.close()
    except Exception:                                                 # noqa: BLE001
        # Closing a client must never fail the walk that has just finished.
        logger.debug("[AI] could not close this loop's SDK client", exc_info=True)
