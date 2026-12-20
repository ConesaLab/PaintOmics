import requests
import json
import logging
import random
import re
import threading
import time

from . import model_fallback
from . import pacing

logger = logging.getLogger(__name__)

# Timeout as (connect, read) tuple.
# - connect: 15s is generous for DNS + TLS handshake
# - read: 180s per chunk — if the API hasn't sent any data in 3 min, it's hung
DEFAULT_TIMEOUT = (15, 180)

# The least budget worth sending a call with: a shorter one only times out,
# and a timeout marks the model down for the calls after it. A caller with
# less time left than this skips the call. Never pass 0 as budget_seconds:
# complete() reads a falsy budget as no budget at all.
MIN_CALL_SECONDS = 3


def ran_out_of_budget(exc):
    """True when a call made with budget_seconds gave up on that budget:
    complete() marks the error raised with under MIN_CALL_SECONDS left, and
    the one whose retry wait the budget refused. Never true without a budget,
    nor for a gateway timeout with time left; a 429 raised after every retry,
    with time still left, is the gateway refusing: see rate_limited."""
    return bool(getattr(exc, "gave_up_at_deadline", False))


# What a gateway says when a prompt outgrew the model's window. LiteLLM raises
# ContextWindowExceededError and the OpenAI client re-raises its 400 as
# BadRequestError with that text: job y712svrXTf (2026-10-29), "Error code:
# 400 ... litellm.ContextWindowExceededError ... your prompt contains at least
# 260645 input tokens"; vLLM and OpenAI word it "maximum context length" or
# code it context_length_exceeded.
CONTEXT_WINDOW_RE = re.compile(r"ContextWindowExceeded|context_length_exceeded|maximum context length|"
                               r"context window|prompt contains at least \d+ input tokens", re.I)


def context_window_exceeded(exc):
    """True when a call failed because its prompt did not fit the model's
    window: not a gateway that failed, and no retry of the same prompt helps."""
    return bool(CONTEXT_WINDOW_RE.search("%s: %s" % (type(exc).__name__, exc)))


def rate_limited(exc):
    """True for the gateway's own 429, as raised once the retries ran out."""
    response = getattr(exc, "response", None)
    return isinstance(exc, requests.exceptions.HTTPError) and getattr(response, "status_code", None) == 429

# Not every OpenAI-compatible gateway implements response_format. Verified
# working on the CSIC gateway (vLLM 0.26.0, guided decoding) on 2026-08-07;
# a self-hosted server behind the same API can still reject it with a 400.
# Probe once per endpoint, remember the answer, and fall back to free-text
# parsing rather than failing the run.
_SCHEMA_SUPPORT = {}       # api_base -> bool
_SCHEMA_SUPPORT_LOCK = threading.Lock()


# Admission control (staying under the key's rate limit rather than retrying
# into it) lives in pacing.py: one budget per endpoint, shared with the Agents
# SDK transport in agent.py.


def embedded_json(text):
    """The outermost JSON object in a reply that wrapped it in prose or a
    fence (from its first "{" to its last "}"), or None: complete_json's
    usual fallback parser, for an endpoint that ignored the schema."""
    text = str(text or "")
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        return json.loads(text[start:end + 1])
    except ValueError:
        return None


def json_schema_format(name, schema):
    """Build the response_format payload for a strict JSON schema."""
    return {"type": "json_schema",
            "json_schema": {"name": name, "strict": True, "schema": schema}}


# DeepSeek-V4-Flash behind the CSIC gateway writes its reasoning into the
# answer's content and closes it with a bare "</think>", usually with no
# "<think>" to open it. 39 of the 50 chat answers stored on paintomics.org on
# 2026-10-28 began like "Now I have the data. Let me compose the
# answer.</think>## FGFR3 in this dataset ...", some after several paragraphs,
# and the page rendered all of it as the answer.
_THINK_CLOSE = "</think>"
_THINK_BLOCK = re.compile(r"<think>.*?</think>", re.DOTALL)


def strip_reasoning(text):
    """A model's text answer without the reasoning it leaked into it.

    Complete ``<think>...</think>`` blocks go first, wherever they sit; then
    everything up to and including the last ``</think>`` left, reasoning whose
    opening tag never arrived; then the surrounding whitespace. Text with no
    ``</think>`` comes back untouched, and so does anything that is not a
    string. When the whole text was reasoning the original is kept: an empty
    answer is stored and shown as a failed question, and a JSON caller's
    fallback parser would get nothing to try.
    """
    if not isinstance(text, str) or _THINK_CLOSE not in text:
        return text
    answer = _THINK_BLOCK.sub("", text).rpartition(_THINK_CLOSE)[2].strip()
    return answer or text


# How a model's reasoning opens when it reached the answer with no "</think>"
# to cut it at: the same DeepSeek-V4-Flash drafts an experiment design as "The
# user asks for a description of the experiment design based on the column
# headers. ... I need to write 2-3 sentences", and under the old 300-token cap
# the answer ended before the tag (jobs laW30Q7bYU, u36I21KMxV, 2026-10-27).
# An answer in the first person ("I performed ...", "First, I treated ...") is
# not one: "I" and "first," alone are no sign; "I need to" and "let me" are.
REASONING_OPENER_RE = re.compile(
    r"^\W*(?:the user\b|user (?:asks|wants)\b|we (?:need|should|must)\b|i need to\b|i (?:should|must|will) "
    r"(?:write|describe|produce|draft)\b|let me\b|let's\b|okay\b|ok\b|alright\b|hmm\b)",
    re.I)


def opens_like_reasoning(text):
    """True when a text, once strip_reasoning has had it, still begins the way
    a model's thinking aloud does (REASONING_OPENER_RE): reasoning with no
    closing tag, which no stripping can separate from an answer."""
    return isinstance(text, str) and bool(REASONING_OPENER_RE.match(text.strip()))


class MissingAPIKeyError(RuntimeError):
    """This server was never given a token for its configured LLM provider.

    Separate from the HTTPError an authenticated-but-rejected key produces:
    that one may be revoked, expired or rate limited and is worth reporting as
    a gateway problem, while this one is a setting nobody filled in and no
    amount of retrying will change it.
    """


def env_var_for_provider(provider_name):
    """The environment variable serverconf reads that provider's key from.

    serverconf.py names them uniformly -- AI_CSIC_API_KEY, AI_OPENROUTER_API_KEY
    -- so the name can be derived rather than kept in a second list that would
    drift. Hyphens become underscores so a locally-added provider still yields a
    legal variable name.
    """
    return "AI_%s_API_KEY" % str(provider_name).replace("-", "_").upper()


class LLMClient:
    """OpenAI-compatible chat completion via requests. Thread-safe (no global state)."""

    def __init__(self, provider_config, provider_name="csic"):
        self.api_base = provider_config["api_base"].rstrip("/")
        self.model = provider_config["model"]

        # An unset secret is the common case on a fresh checkout, and sending it
        # anyway produces "Bearer " -- which the CSIC gateway rejects with
        # "Malformed API Key ... Ensure Key has `Bearer ` prefix", wording that
        # sends the reader after a prefix the code already sends. Refuse here,
        # before any caller spends a literature-retrieval phase on a run that
        # cannot finish. Stripped because a token pasted out of a web console
        # routinely carries a trailing newline, which the header would forward
        # verbatim and the gateway would reject as a different malformed key.
        self.api_key = (provider_config.get("api_key") or "").strip()
        # The ladder: the configured model, then its fallbacks (see
        # model_fallback). `model_used` names whichever rung answered last,
        # for a caller that records provenance.
        self.provider_name = provider_name
        self.candidates = model_fallback.candidates(provider_config, provider_name)
        self.model_used = None
        if not self.api_key:
            raise MissingAPIKeyError(
                "No API key configured for the '%s' AI provider. Set %s in the "
                "server environment (tokens are self-service at "
                "https://console.llm.iiia.es for the CSIC gateway), then "
                "restart the server. To turn the feature off instead, set "
                "AI_INTERPRETATION_ENABLED=false."
                % (provider_name, env_var_for_provider(provider_name)))

    def supports_schema(self):
        """Whether this endpoint has accepted response_format so far.

        Optimistic until proven otherwise: unknown endpoints are tried once,
        and a 400 demotes them permanently for the process lifetime.
        """
        with _SCHEMA_SUPPORT_LOCK:
            return _SCHEMA_SUPPORT.get(self.api_base, True)

    def _demote_schema(self):
        with _SCHEMA_SUPPORT_LOCK:
            if _SCHEMA_SUPPORT.get(self.api_base, True):
                logger.warning(
                    "Endpoint %s rejected response_format; falling back to "
                    "free-text parsing for the rest of this process.",
                    self.api_base)
            _SCHEMA_SUPPORT[self.api_base] = False

    def complete(self, messages, max_tokens=4096, temperature=0.3,
                 response_format=None, timeout=None, stream=False,
                 max_attempts=3, budget_seconds=None):
        """One chat completion, returned as a string.

        `stream=True` asks the gateway for server-sent events and folds the
        deltas back into one string. On the CSIC gateway that is not an
        optimisation but the difference between an answer and none: LiteLLM
        gives a NON-streamed request about 120 s before it retries the backend
        itself, so a long generation never completes that way, while a stream
        is judged per read and runs for as long as tokens keep coming.

        `budget_seconds` is a wall clock over the WHOLE call -- every attempt,
        every backoff, every model on the ladder and the streamed body itself.
        A caller with someone waiting on the other end (a browser polling a
        ticket) sets it so this call gives up FIRST and says why; without it a
        stream that trickles a token a minute holds a worker and a queue slot
        until the gateway decides to stop. `max_attempts` bounds the retries
        per model the same way. Both default to the behaviour every existing
        caller had.

        The configured model is asked first unless it is known to be down;
        when it fails in a way that says "not served" (see
        model_fallback.falls_back) the next model on the ladder is asked at
        once, and the failed one is skipped for a while. `self.model_used`
        says which one answered.

        The answer comes back without the reasoning a model leaks into it
        (see strip_reasoning).
        """
        # Drop the schema up front on an endpoint already known to reject it,
        # so we pay the 400 once per process rather than once per call.
        if response_format is not None and not self.supports_schema():
            response_format = None

        attempts = max(1, int(max_attempts))
        deadline = (time.monotonic() + budget_seconds) if budget_seconds else None

        ladder = model_fallback.ordered(self.api_base, self.candidates)
        for index, model in enumerate(ladder):
            remaining = ladder[index + 1:]
            try:
                content = self._complete_one(
                    model, messages, max_tokens, temperature, response_format,
                    timeout, stream, attempts, deadline, fail_fast=bool(remaining))
            except Exception as e:
                # The budget, not the gateway, ended the call when it has no
                # time left for another: decided by the clock, since a timeout
                # with most of the budget left is the gateway's own. Then no
                # rung has time to try.
                if deadline is not None and deadline - time.monotonic() < MIN_CALL_SECONDS:
                    e.gave_up_at_deadline = True
                ended_by_budget = getattr(e, "gave_up_at_deadline", False)
                if model_fallback.falls_back(e):
                    # Remembered even for the last rung: the next call's
                    # ordering, and the probe's verdict, read this. A timeout
                    # the budget cut short says nothing about the model; an
                    # error the gateway answered does, whatever the clock.
                    if not (ended_by_budget and isinstance(e, requests.exceptions.Timeout)):
                        model_fallback.mark_down(self.api_base, model, e)
                    if remaining and not ended_by_budget:
                        logger.warning("LLM model %s failed (%s); asking %s instead",
                                       model, type(e).__name__, remaining[0])
                        continue
                raise
            model_fallback.mark_up(self.api_base, model)
            self.model_used = model
            if model != self.model:
                logger.warning("LLM answer came from fallback model %s, not the "
                               "configured %s", model, self.model)
            # Here rather than in _fold_stream, so a streamed and a plain answer
            # are both cleaned, and before complete_json's json.loads, so a JSON
            # object the model prefixed with its reasoning still parses.
            return strip_reasoning(content)
        raise RuntimeError("no model configured for provider %r" % self.provider_name)

    def _complete_one(self, model, messages, max_tokens, temperature,
                      response_format, timeout, stream, attempts, deadline,
                      fail_fast=False):
        """The retry loop for ONE model. `fail_fast`: another rung is waiting,
        so a failure that would move to it is raised at once instead of being
        retried here with a backoff."""

        def _retry_now(err):
            # The retries that go straight to the next attempt (the schema
            # demotion, the streamed escalation) obey the same floor.
            if deadline is not None and deadline - time.monotonic() < MIN_CALL_SECONDS:
                err.gave_up_at_deadline = True
                raise err

        def _backoff(seconds, err):
            # A retry that cannot finish inside the budget only delays an
            # answer nobody will be there to read. Stop here instead -- and a
            # wait that would leave the retry under MIN_CALL_SECONDS is one.
            if deadline is not None and time.monotonic() + seconds + MIN_CALL_SECONDS >= deadline:
                # Same type as before (model fallback reads it); the mark
                # tells "the budget refused the wait" from "every retry
                # was refused" for a caller that reports running out of time.
                err.gave_up_at_deadline = True
                raise err
            time.sleep(seconds)

        # One escalation per model: on 2026-09-08 the CSIC gateway answered
        # a plain request with a 500 and the same request streamed with the
        # answer (LiteLLM routes the two to different backends). Cheaper to
        # try than the next model, and the folded stream is the same string.
        retried_streamed = False

        for attempt in range(attempts):
            # The slot first, then the budget: the wait for it is spent out of
            # the call's budget, so what is left -- and the read timeout cut
            # to it below -- is measured after it. Before, both were computed
            # first, and a call with 10 s left could queue 28 s behind a walk's
            # fan-out and then post with a 10 s timeout.
            self._wait_for_slot(model, deadline)
            attempt_timeout = timeout or DEFAULT_TIMEOUT
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise requests.exceptions.Timeout(
                        "LLM call exceeded its budget before attempt %d of %s"
                        % (attempt + 1, model))
                # A socket read that is blocked cannot see the deadline, so
                # the last attempt must not be allowed a read longer than
                # what is left -- or the budget is the budget plus one read
                # timeout, and that attempt outlives the browser's patience.
                connect, read = attempt_timeout
                attempt_timeout = (min(connect, remaining), min(read, remaining))
            try:
                logger.info(f"LLM complete: model={model}, "
                            f"msgs={len(messages)}, max_tokens={max_tokens} "
                            f"(attempt {attempt + 1})")
                payload = {"model": model, "messages": messages,
                           "max_tokens": max_tokens, "temperature": temperature}
                if response_format is not None:
                    payload["response_format"] = response_format
                if stream:
                    payload["stream"] = True
                r = requests.post(
                    f"{self.api_base}/chat/completions",
                    headers={"Authorization": f"Bearer {self.api_key}",
                             "Content-Type": "application/json"},
                    json=payload,
                    timeout=attempt_timeout,
                    stream=stream,
                )
                # Before raise_for_status: a 429 carries the key's limit too.
                pacing.learn(self.api_base, r.headers)
                r.raise_for_status()
                if stream:
                    content = self._fold_stream(r, deadline)
                else:
                    content = r.json()["choices"][0]["message"]["content"]
                logger.info(f"LLM complete: got {len(content)} chars")
                return content
            except (requests.exceptions.Timeout, requests.exceptions.ConnectionError) as e:
                logger.warning(f"LLM request failed (attempt {attempt + 1}/{attempts}): {e}")
                if fail_fast:
                    raise
                if attempt < attempts - 1:
                    _backoff(5 * (attempt + 1), e)  # 5s, 10s backoff
                    continue
                raise
            except requests.exceptions.HTTPError as e:
                # A retired/unknown model name arrives as HTTP 400 on LiteLLM
                # ("Invalid model name passed in model=..."). Raise straight
                # to complete()'s ladder before schema demotion, so a missing
                # model neither demotes response_format nor retries itself.
                if model_fallback.is_unknown_model_error(e):
                    logger.error(f"LLM HTTP {e.response.status_code}: {e.response.text[:500]}")
                    raise
                # A 400 while we were asking for a schema is the signature of a
                # gateway that doesn't implement response_format. Retry once
                # without it so the caller's text parser can still run, instead
                # of failing a job over an optional feature.
                if (e.response is not None and e.response.status_code == 400
                        and response_format is not None):
                    self._demote_schema()
                    response_format = None
                    _retry_now(e)
                    continue
                # 429 is the one 4xx that DOES self-heal. It was being lumped in
                # with auth/bad-request and raised immediately, so a moment of
                # rate limiting on a shared gateway killed a whole multi-minute
                # job at the last phase. Back off and retry, honouring
                # Retry-After when the server sends one. Never a reason to
                # change model: the key is throttled, not the model.
                if e.response is not None and e.response.status_code == 429:
                    if attempt < attempts - 1:
                        wait = 5 * (attempt + 1)
                        try:
                            wait = max(wait, int(e.response.headers.get("Retry-After", 0)))
                        except (AttributeError, TypeError, ValueError):
                            pass  # missing or unusable Retry-After: keep the backoff
                        # Jitter, because a fixed schedule makes every worker
                        # that hit the ceiling in the same second retry in the
                        # same second, re-triggering it. Additive and one-sided
                        # so the wait can only grow -- never dipping back under
                        # a Retry-After the server explicitly asked for.
                        wait += random.uniform(0, 0.5 * wait)
                        logger.warning("LLM rate limited (429), retrying in %ss "
                                       "(attempt %d/%d)", wait, attempt + 1, attempts)
                        _backoff(wait, e)
                        continue
                    logger.error("LLM rate limited (429) after %d attempts", attempts)
                    raise
                # Don't retry other 4xx errors (auth, bad request) — they won't self-heal
                if e.response is not None and 400 <= e.response.status_code < 500:
                    logger.error(f"LLM HTTP {e.response.status_code}: {e.response.text[:500]}")
                    raise
                logger.warning(f"LLM server error (attempt {attempt + 1}/{attempts}): {e}")
                if not stream and not retried_streamed and attempt < attempts - 1:
                    retried_streamed = True
                    stream = True
                    logger.warning("LLM retrying the same request to %s streamed", model)
                    _retry_now(e)
                    continue
                if fail_fast:
                    raise
                if attempt < attempts - 1:
                    _backoff(5 * (attempt + 1), e)
                    continue
                raise
        # Every branch above returns, raises or continues; this is reached
        # only when the last attempt ended in a `continue` (a schema
        # demotion), which used to return None into a JSON parser.
        raise requests.exceptions.HTTPError(
            "LLM request to %s gave no answer in %d attempts" % (model, attempts))

    def _wait_for_slot(self, model, deadline):
        """Wait for this gateway's next request slot (pacing.py). When the
        wait would leave the call under MIN_CALL_SECONDS of its budget, the
        slot goes back unused and the attempt fails as a call whose budget ran
        out does: a Timeout marked gave_up_at_deadline, which ran_out_of_budget
        reads and no fallback model is asked after. Raised outside the
        attempt's try, so it is never retried as the gateway's timeout. So
        does a wait the caller's stage ended (pacing.stopped_by)."""
        pacer = pacing.pacer_for(self.api_base)
        if pacer is None:
            return
        left = None if deadline is None else deadline - time.monotonic()
        stop = pacing.current_stop()
        if pacer.acquire(left, MIN_CALL_SECONDS, cancel=stop):
            return
        if stop is not None and stop.is_set():
            err = requests.exceptions.Timeout(
                "LLM call to %s not sent: its stage ended while it waited for the gateway's rate limit" % model)
        else:
            err = requests.exceptions.Timeout(
                "LLM call to %s not sent: the gateway's rate limit queued it past its budget (%.0fs left)"
                % (model, left))
        err.gave_up_at_deadline = True
        raise err

    @staticmethod
    def _fold_stream(response, deadline):
        """Concatenate the content deltas of a streamed chat completion.

        `deadline` is a time.monotonic() value or None. It is checked between
        events because the per-read timeout cannot see a gateway under load
        that keeps the stream alive at a token a minute. The response is
        closed on every path: a finished stream returns its connection to the
        pool, a cut one is dropped rather than left half-read.
        """
        parts = []
        try:
            for line in response.iter_lines():
                if deadline is not None and time.monotonic() > deadline:
                    raise requests.exceptions.Timeout(
                        "streamed completion exceeded its budget after %d chars"
                        % sum(len(p) for p in parts))
                if not line:
                    continue
                if isinstance(line, bytes):
                    line = line.decode("utf-8", "replace")
                if not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if data == "[DONE]":
                    break
                try:
                    chunk = json.loads(data)
                except json.JSONDecodeError:
                    continue
                if not isinstance(chunk, dict):
                    continue
                if chunk.get("error"):
                    # LiteLLM reports a backend failure mid-stream as an event,
                    # not a status code. It is as transient as a 503 would be.
                    raise requests.exceptions.ConnectionError(
                        "gateway error mid-stream: %s" % json.dumps(chunk["error"])[:300])
                choices = chunk.get("choices") or []
                if not choices:
                    continue
                delta = (choices[0].get("delta") or {}).get("content")
                if delta:
                    parts.append(delta)
        finally:
            try:
                response.close()
            except Exception:
                pass
        return "".join(parts)

    def complete_json(self, messages, schema_name, schema, fallback_parser,
                      max_tokens=4096, temperature=0.3, timeout=None, budget_seconds=None):
        """Schema-enforced JSON with the hand-rolled parser as a safety net.

        Returns the parsed dict. The schema does the work wherever the gateway
        supports it; ``fallback_parser`` covers gateways that don't and the
        residual case of a model emitting valid-but-unexpected JSON.

        This is deliberately additive: every caller keeps its parser, so the
        worst case is exactly today's behaviour. ``budget_seconds`` is
        ``complete``'s wall clock over the whole call, backoffs included.
        """
        text = self.complete(
            messages, max_tokens=max_tokens, temperature=temperature,
            response_format=json_schema_format(schema_name, schema), timeout=timeout,
            budget_seconds=budget_seconds)
        try:
            parsed = json.loads(text)
            if isinstance(parsed, dict):
                return parsed
        except (json.JSONDecodeError, ValueError, TypeError):
            pass
        return fallback_parser(text)

    def complete_with_tools(self, messages, tools, tool_executor,
                            max_tokens=4096, temperature=0.3, max_iterations=5,
                            timeout=None):
        """Chat completion with function-calling tool loop.

        Args:
            messages: Conversation messages (will be mutated with tool interactions).
            tools: List of tool definitions in OpenAI function-calling format.
            tool_executor: Callable(tool_name: str, args: dict) -> str.
            max_iterations: Safety cap on tool-call round-trips.

        Returns:
            Final text content from the assistant (after all tool calls resolved),
            without the reasoning a model leaks into it (see strip_reasoning).
        """
        for iteration in range(max_iterations):
            for attempt in range(3):  # 2 retries on network errors
                # The rung believed up; a failure below demotes it, so the
                # next attempt reads a different head.
                model = model_fallback.ordered(self.api_base, self.candidates)[0]
                try:
                    logger.info(f"LLM tool loop iter={iteration + 1}/{max_iterations}, "
                                f"model={model}, msgs={len(messages)} (attempt {attempt + 1})")
                    r = requests.post(
                        f"{self.api_base}/chat/completions",
                        headers={
                            "Authorization": f"Bearer {self.api_key}",
                            "Content-Type": "application/json",
                        },
                        json={
                            "model": model,
                            "messages": messages,
                            "tools": tools,
                            "max_tokens": max_tokens,
                            "temperature": temperature,
                        },
                        timeout=timeout or DEFAULT_TIMEOUT,
                    )
                    r.raise_for_status()
                    model_fallback.mark_up(self.api_base, model)
                    self.model_used = model
                    break
                except (requests.exceptions.Timeout, requests.exceptions.ConnectionError) as e:
                    logger.warning(f"LLM tool request failed (attempt {attempt + 1}/3): {e}")
                    model_fallback.mark_down(self.api_base, model, e)
                    if attempt < 2:
                        if len(self.candidates) == 1:
                            time.sleep(5 * (attempt + 1))
                        continue
                    raise
                except requests.exceptions.HTTPError as e:
                    if e.response is not None and 400 <= e.response.status_code < 500:
                        logger.error(f"LLM HTTP {e.response.status_code}: {e.response.text[:500]}")
                        raise
                    logger.warning(f"LLM server error (attempt {attempt + 1}/3): {e}")
                    model_fallback.mark_down(self.api_base, model, e)
                    if attempt < 2:
                        if len(self.candidates) == 1:
                            time.sleep(5 * (attempt + 1))
                        continue
                    raise

            resp_msg = r.json()["choices"][0]["message"]
            tool_calls = resp_msg.get("tool_calls")

            if not tool_calls:
                # No more tool calls — return the final text answer. A null
                # content reads as no answer, not as a TypeError on len().
                content = strip_reasoning(resp_msg.get("content") or "")
                logger.info(f"LLM tool loop done at iter={iteration + 1}, got {len(content)} chars")
                return content

            # Append the assistant message (with tool_calls) to conversation
            messages.append(resp_msg)

            # Execute each tool and append results
            for tc in tool_calls:
                fn_name = tc["function"]["name"]
                try:
                    fn_args = json.loads(tc["function"]["arguments"])
                except (json.JSONDecodeError, KeyError):
                    fn_args = {}

                logger.info(f"LLM tool call: {fn_name}({fn_args})")
                result_str = tool_executor(fn_name, fn_args)
                logger.info(f"LLM tool result: {fn_name} -> {len(result_str)} chars")
                messages.append({
                    "role": "tool",
                    "tool_call_id": tc["id"],
                    "content": result_str,
                })

        # Safety: if we exhausted iterations, do one final call without tools
        logger.warning("Tool loop reached max_iterations, making final call without tools")
        return self.complete(messages, max_tokens=max_tokens, temperature=temperature)

