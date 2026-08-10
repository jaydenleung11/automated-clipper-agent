"""Tests for the chat refinement loop: llm_client.py.

Same style as the rest of tests/: a standalone script with a hand-rolled
expect(), run it directly, non-zero exit on failure. No pytest.

Everything here runs offline against a fake OpenAI-compatible client and a fake
CampaignSession. No API key is read, no network call is made, and ffmpeg is
never invoked. The compliance assertions are NOT faked -- the stub session
calls the real `clipper.compliance` checker so the tri-state
`required_text_burned` behaviour is genuinely exercised end to end through the
engine.

What this file is really guarding:

  * a mutating edit cannot reach the model without the Python compliance
    verdict attached to it,
  * the model's prose can never become the compliance answer,
  * a compliance check that fails to run surfaces as "unverified" rather than
    as silence that reads like a pass,
  * history is never trimmed in a way that orphans a tool reply,
  * a model-supplied tool name can never reach getattr().
"""
import json
import re
import sys
import tempfile
from dataclasses import fields as dc_fields, replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from clipper.compliance import Status, check_compliance
from clipper.media import MediaInfo
from clipper.models import (
    AspectRatio, Brief, DurationRange, RequiredElements,
)
from clipper.tools import TOOL_SCHEMAS, ToolResult

from clipper import llm_client
from clipper.llm_client import (
    ALL_PROVIDERS, API_KEY_ENV, CHAT_MODEL, COMPLIANCE_STATUSES,
    DASHSCOPE_BASE_URL, DASHSCOPE_SINGAPORE_BASE_URL, PARKED_PROVIDERS,
    GEMINI_BASE_URL, GEMINI_MODEL, GROQ_BASE_URL, GROQ_MODEL,
    MUTATING_TOOLS, OLLAMA_CLOUD_BASE_URL, OLLAMA_MODEL, OPENAI_TOOLS,
    OPENROUTER_BASE_URL, OPENROUTER_MODEL, PRIMARY_PROVIDER, PROVIDER_CHAIN,
    PROVIDER_ENV_VARS, QWEN_MODEL, TRANSIENT_RETRY_ATTEMPTS, CampaignNotFound,
    ChatEngine, ChatHistoryStore, ChatTurnResult, ComplianceEntry,
    InvalidRequest, LLMNotConfigured, ProviderChainExhausted, ProviderConfig,
    ProviderRouter, ToolCallRecord, CHAT_MODEL_CHOICES, _drop_null_optionals,
    chain_for_choice, resolve_model_choice,
    api_key_configured, build_dispatch,
    build_system_prompt, configured_providers, is_auth_error, is_quota_error,
    is_transient_server_error, provider_key_present, redact, require_api_key,
    resolve_campaign_dir, retry_delay_s, to_openai_tools, trim_history,
)

fails = []
def expect(cond, msg):
    if not cond:
        fails.append(msg)
    print(f"{'ok  ' if cond else 'FAIL'} {msg}")


tmp = Path(tempfile.mkdtemp(prefix="llm_client_"))
LLM_SOURCE = (Path(__file__).resolve().parent.parent / "clipper" / "llm_client.py").read_text(
    encoding="utf-8"
)
# server.py imports fastapi, which is not installed, so it cannot be imported
# here. Its request/response *logic* lives in llm_client precisely so it can be
# tested; what is left in server.py is transport, checked by reading the source.
SERVER_SOURCE = (
    Path(__file__).resolve().parent.parent / "clipper" / "server.py"
).read_text(encoding="utf-8")


# ==========================================================================
# Fakes
# ==========================================================================


class FakeFunction:
    def __init__(self, name, arguments):
        self.name = name
        self.arguments = arguments


class FakeToolCall:
    def __init__(self, call_id, name, arguments):
        self.id = call_id
        self.type = "function"
        self.function = FakeFunction(name, arguments)


class FakeMessage:
    def __init__(self, content=None, tool_calls=None):
        self.content = content
        self.tool_calls = tool_calls


class FakeChoice:
    def __init__(self, message):
        self.message = message


class FakeUsage:
    def __init__(self, p=10, c=5):
        self.prompt_tokens = p
        self.completion_tokens = c
        self.total_tokens = p + c


class FakeResponse:
    def __init__(self, message):
        self.choices = [FakeChoice(message)]
        self.usage = FakeUsage()


class FakeClient:
    """Replays a script of responses and records every request it was sent."""

    def __init__(self, script):
        self.script = list(script)
        self.requests = []
        self.chat = self
        self.completions = self

    def create(self, **kwargs):
        self.requests.append(kwargs)
        if not self.script:
            # Keep answering so an over-running loop is visible as `truncated`
            # rather than as an IndexError.
            return FakeResponse(FakeMessage(content="(no more scripted replies)"))
        item = self.script.pop(0)
        return item() if callable(item) else item


def make_brief(campaign_dir):
    return Brief(
        campaign_name="Acme Launch",
        campaign_dir=campaign_dir,
        required=RequiredElements(
            aspect_ratio=AspectRatio(9, 16),
            duration=DurationRange(15.0, 30.0),
            on_screen_text="BUY NOW",
            hashtags=["#ad"],
            use_source_audio=True,
        ),
    )


class FakeSession:
    """Stands in for CampaignSession without ffmpeg, candidates.json, or a brief file.

    The compliance method is the real thing: it calls clipper.compliance so
    tri-state behaviour is exercised for real, not asserted against a canned dict.
    """

    def __init__(self, root, *, text_burned=None, compliance_ok=True, compliance_raises=False):
        self.campaign_dir = root
        self.output_dir = root / "output"
        self.output_dir.mkdir(parents=True, exist_ok=True)
        self.brief = make_brief(root)
        self.notes = []
        self.candidates = {"candidate_01": object(), "candidate_02": object()}
        self.clip = self.output_dir / "candidate_01.mp4"
        self.clip.write_bytes(b"\x00" * 256)

        self.text_burned = text_burned
        self.compliance_ok = compliance_ok
        self.compliance_raises = compliance_raises
        self.calls = []

    # -- the nine model-facing tools ------------------------------------

    def _mutate(self, tool, **kwargs):
        self.calls.append((tool, kwargs))
        clip_id = str(kwargs.get("clip_id", "candidate_01"))
        return ToolResult(
            ok=True,
            tool=tool,
            message=f"{tool} applied to {clip_id}.",
            clip_id=clip_id,
            data={"revision": 1},
            warnings=["snapped to a nearby boundary"],
        )

    def recut(self, **kwargs):
        return self._mutate("recut", **kwargs)

    def update_captions(self, **kwargs):
        return self._mutate("update_captions", **kwargs)

    def update_audio(self, **kwargs):
        return self._mutate("update_audio", **kwargs)

    def set_framing(self, **kwargs):
        return self._mutate("set_framing", **kwargs)

    def adjust_pacing(self, **kwargs):
        return self._mutate("adjust_pacing", **kwargs)

    def place_image_overlay(self, **kwargs):
        return self._mutate("place_image_overlay", **kwargs)

    def remove_image_overlay(self, **kwargs):
        return self._mutate("remove_image_overlay", **kwargs)

    def list_alternate_moments(self, **kwargs):
        self.calls.append(("list_alternate_moments", kwargs))
        return ToolResult(
            ok=True, tool="list_alternate_moments", message="2 moments.",
            data={"moments": []},
        )

    def check_requirement_compliance(self, **kwargs):
        clip_id = str(kwargs.get("clip_id", ""))
        self.calls.append(("check_requirement_compliance", kwargs))
        if self.compliance_raises:
            raise RuntimeError("ffprobe fell over")
        if not self.compliance_ok:
            return ToolResult(
                ok=False, tool="check_requirement_compliance",
                message=f"{clip_id} has not been rendered yet.", clip_id=clip_id,
            )
        info = MediaInfo(
            path=self.clip, duration=20.0, width=1080, height=1920, fps=30.0,
            has_video=True, has_audio=True, video_codec="h264", audio_codec="aac",
        )
        report = check_compliance(
            self.brief, self.clip, info=info,
            required_text_burned=self.text_burned,
        )
        violations = [r.element for r in report.failures]
        return ToolResult(
            ok=True, tool="check_requirement_compliance",
            message=f"{clip_id}: {report.summary()}", clip_id=clip_id,
            compliance=report.to_dict(), violations=violations,
        )


def engine_for(session, script, **kw):
    history = ChatHistoryStore(session.output_dir / "chat_history.json")
    return ChatEngine(session, history, FakeClient(script), **kw)


def tool_msgs(client):
    """Every role:"tool" message the engine sent back on the last request."""
    if not client.requests:
        return []
    return [m for m in client.requests[-1]["messages"] if m.get("role") == "tool"]


import os as _os


class no_provider_keys:
    """Context manager: unset every tier's key, then put them back.

    Nothing in here reads a key value -- it moves the strings between
    os.environ and a dict so the "no key configured" paths are testable on a
    machine that does have keys set.

    `load_env_file` is stubbed out for the duration as well. Without that,
    `require_api_key`'s "did you forget to load .env?" recovery re-reads the
    real .env and puts the keys straight back, so these tests would silently
    stop testing anything the moment python-dotenv is installed. That is
    exactly what happened once the live-call work installed it.
    """

    def __enter__(self):
        self.stash = {k: _os.environ.pop(k) for k in PROVIDER_ENV_VARS if k in _os.environ}
        self._real_loader = llm_client.load_env_file
        llm_client.load_env_file = lambda *a, **k: None
        return self

    def __exit__(self, *a):
        llm_client.load_env_file = self._real_loader
        _os.environ.update(self.stash)
        return False


# Synthetic, shape-only stand-ins -- one per tier, because the five providers
# do NOT share a key prefix and a fixture set built only from `sk-...` hid
# three real leaks. None of these is a real credential; nothing here reads .env.
FAKE_KEYS = {
    "dashscope": "sk-" + "a1b2c3d4e5f6a7b8c9d0e1f2a3b4c5d6",
    "openrouter": "sk-or-v1-" + "9f8e7d6c5b4a39281706f5e4d3c2b1a0",
    "groq": "gsk_" + "AbCdEf0123456789GhIjKl0123456789MnOpQr012345",
    "google": "AIza" + "SyA0b1C2d3E4f5G6h7I8j9K0l1M2n3O4p5Q6",
    # No pinnable prefix at all -- the whole point of the opaque-token sweep.
    "ollama": "7f3c1a9e40b24d5e8a6b2c0d19e7f4a3",
}


# ==========================================================================
print("=== provider chain constants ===")
# ==========================================================================

expect(
    [p.name for p in PROVIDER_CHAIN]
    == ["groq", "openrouter", "gemini", "ollama"],
    f"the ACTIVE chain is in the mandated order (got {[p.name for p in PROVIDER_CHAIN]})",
)
expect(
    [p.name for p in ALL_PROVIDERS]
    == ["qwen", "groq", "openrouter", "gemini", "ollama"],
    f"every tier is still DEFINED, parked ones included -- parking must not "
    f"delete provider code (got {[p.name for p in ALL_PROVIDERS]})",
)
expect(PRIMARY_PROVIDER is PROVIDER_CHAIN[0], "the primary is tier 1")
expect(
    PROVIDER_ENV_VARS == (
        "DASHSCOPE_API_KEY", "GROQ_API_KEY", "OPENROUTER_API_KEY",
        "GOOGLE_API_KEY", "OLLAMA_API_KEY",
    ),
    f"each tier names its own env var (got {PROVIDER_ENV_VARS})",
)
expect(
    [p.base_url for p in ALL_PROVIDERS] == [
        # US, not Singapore: measured live, this project's DashScope key 401s
        # on dashscope-intl and authenticates on dashscope-us.
        "https://dashscope-us.aliyuncs.com/compatible-mode/v1",
        "https://api.groq.com/openai/v1",
        "https://openrouter.ai/api/v1",
        "https://generativelanguage.googleapis.com/v1beta/openai/",
        "https://ollama.com/v1",
    ],
    "every base_url matches the provider's documented OpenAI-compatible host",
)
expect(
    DASHSCOPE_SINGAPORE_BASE_URL
    == "https://dashscope-intl.aliyuncs.com/compatible-mode/v1"
    and DASHSCOPE_SINGAPORE_BASE_URL != DASHSCOPE_BASE_URL,
    "the Singapore host is kept, documented, and NOT the one in use",
)
# The stale-CLAUDE.md trap: Ollama here is the hosted Cloud service, not a
# local app, and it does take a key.
expect(OLLAMA_CLOUD_BASE_URL == "https://ollama.com/v1", "Ollama is Ollama Cloud")
expect("localhost" not in LLM_SOURCE and "11434" not in LLM_SOURCE,
       "nothing probes for a local Ollama app")
expect("/api/v1" not in OLLAMA_CLOUD_BASE_URL, "Ollama Cloud is /v1, not /api/v1")
expect(
    ALL_PROVIDERS[-1].env_var == "OLLAMA_API_KEY",
    "Ollama Cloud is keyed like every other tier",
)
expect(GEMINI_BASE_URL.endswith("/openai/") and "import google" not in LLM_SOURCE,
       "Gemini goes through the OpenAI-compat endpoint, not the native SDK")
expect(GEMINI_MODEL.startswith("gemini-") and GROQ_MODEL and OPENROUTER_MODEL.endswith(":free"),
       "each tier's model id looks like that provider's own id format")
expect(GROQ_BASE_URL.endswith("/openai/v1") and OPENROUTER_BASE_URL.endswith("/api/v1"),
       "Groq and OpenRouter use their documented OpenAI-compatible paths")

# Backwards-compatible aliases still point at the primary -- the ACTIVE one.
expect(CHAT_MODEL == GROQ_MODEL,
       f"CHAT_MODEL aliases the active primary (got {CHAT_MODEL!r})")
expect(API_KEY_ENV == "GROQ_API_KEY", "API_KEY_ENV aliases the active primary's variable")
expect(QWEN_MODEL == "qwen-plus",
       "the parked tier keeps its model constant -- parking is not deletion")
expect(DASHSCOPE_BASE_URL == PARKED_PROVIDERS[0].base_url,
       "the DashScope url constant is the parked tier's, and still wired up")

# --- the regression that would silently mislead: "primary" drifting from the
# --- head of the chain that is actually used.
expect(PRIMARY_PROVIDER is PROVIDER_CHAIN[0],
       f"PRIMARY_PROVIDER IS the active chain head (got "
       f"{PRIMARY_PROVIDER.name!r} vs {PROVIDER_CHAIN[0].name!r})")
expect(CHAT_MODEL == PROVIDER_CHAIN[0].model and API_KEY_ENV == PROVIDER_CHAIN[0].env_var,
       "the primary aliases follow the active chain head, not a parked tier")
expect(all(p.enabled for p in PROVIDER_CHAIN),
       "no parked tier can appear in the active chain")
expect(not any(p.enabled for p in PARKED_PROVIDERS),
       "and nothing enabled is filed as parked")
expect(tuple(PROVIDER_CHAIN) + tuple(PARKED_PROVIDERS) != ()
       and {p.name for p in PROVIDER_CHAIN} | {p.name for p in PARKED_PROVIDERS}
       == {p.name for p in ALL_PROVIDERS},
       "active + parked accounts for every tier -- none can go missing")
expect("PROVIDER_CHAIN: tuple[ProviderConfig, ...] = tuple(" in LLM_SOURCE,
       "the active chain is DERIVED from the enabled flags, not hand-listed "
       "(a hand-listed copy is what would let the two drift)")

# --- parking is discoverable, reversible, and honest about why -------------
expect([p.name for p in PARKED_PROVIDERS] == ["qwen"],
       f"exactly the Qwen tier is parked (got {[p.name for p in PARKED_PROVIDERS]})")
_qwen = PARKED_PROVIDERS[0]
expect(_qwen.enabled is False, "the parked tier is switched off by one flag")
expect(LLM_SOURCE.count("enabled=False") == 1,
       "one switch, one place -- flipping it is the whole re-enable procedure")
for _phrase in ("US-region", "AllocationQuota.FreeTierOnly", "free quota",
                "enabled=True"):
    expect(_phrase in _qwen.parked_reason,
           f"the parked reason records {_phrase!r} so the next reader knows why")
expect("never been verified" in _qwen.parked_reason,
       "and warns that its guardrail behaviour stays UNVERIFIED")
expect(_qwen.model == QWEN_MODEL and _qwen.env_var == "DASHSCOPE_API_KEY"
       and _qwen.base_url == DASHSCOPE_BASE_URL,
       "the parked tier is still fully configured, ready to switch back on")

# One constant per provider, each written down exactly once.
MODEL_IDS = [QWEN_MODEL, GROQ_MODEL, OPENROUTER_MODEL, GEMINI_MODEL, OLLAMA_MODEL]
expect(len(set(MODEL_IDS)) == 5, f"five distinct model ids (got {MODEL_IDS})")
for mid in MODEL_IDS:
    expect(LLM_SOURCE.count(f'"{mid}"') == 1,
           f"model id {mid!r} is written down exactly once, as its constant")
for url in [p.base_url for p in ALL_PROVIDERS] + [DASHSCOPE_SINGAPORE_BASE_URL]:
    expect(LLM_SOURCE.count(f'"{url}"') == 1,
           f"base_url {url!r} is written down exactly once")
expect(
    [p.model for p in ALL_PROVIDERS] == MODEL_IDS,
    "the chain uses the named constants, not inline literals",
)

expect("anthropic" not in LLM_SOURCE.lower(), "no leftover Anthropic SDK references")
expect("input_schema" not in json.dumps(OPENAI_TOOLS), "no Anthropic-style input_schema on the wire")


# ==========================================================================
print("\n=== schema translation (one source of truth) ===")
# ==========================================================================

want_names = {s["name"] for s in TOOL_SCHEMAS}
got_names = {t["function"]["name"] for t in OPENAI_TOOLS}
expect(got_names == want_names, f"translated set matches TOOL_SCHEMAS name-for-name: {sorted(got_names)}")
expect(len(OPENAI_TOOLS) == len(TOOL_SCHEMAS), "no tools invented or dropped in translation")
# An exact count so a new model-facing capability forces a human to look at it.
expect(len(want_names) == 9, f"nine model-facing tools (got {len(want_names)})")
expect("open_campaign" not in got_names, "open_campaign is not exposed to the model")

for tool in OPENAI_TOOLS:
    expect(tool["type"] == "function", f"{tool['function']['name']}: OpenAI-style function envelope")
    fn = tool["function"]
    expect(set(fn) == {"name", "description", "parameters"}, f"{fn['name']}: exactly the OpenAI keys")
    expect(fn["parameters"]["type"] == "object", f"{fn['name']}: parameters is an object schema")
    expect(bool(json.dumps(tool)), f"{fn['name']}: JSON-serialisable")

by_name = {s["name"]: s for s in TOOL_SCHEMAS}
for tool in OPENAI_TOOLS:
    fn = tool["function"]
    expect(
        fn["description"] == by_name[fn["name"]]["description"],
        f"{fn['name']}: description carried over verbatim, not reworded",
    )

pacing = [t for t in OPENAI_TOOLS if t["function"]["name"] == "adjust_pacing"][0]
expect(
    "Does NOT add internal jump cuts or change playback speed."
    in pacing["function"]["description"],
    "adjust_pacing's scope limit reaches the model verbatim (no jump cuts, no speed change)",
)

# The one dialect fix the translator is allowed to make: union `type: [...]`
# becomes `anyOf`. It must be lossless.
style_param = [t for t in OPENAI_TOOLS if t["function"]["name"] == "update_captions"][0][
    "function"
]["parameters"]["properties"]["style"]
expect("type" not in style_param, "union type list rewritten out of `type`")
expect(
    style_param.get("anyOf") == [
        {"type": "string"}, {"type": "object"}, {"type": "null"},
    ],
    f"union type normalised losslessly to anyOf, plus the null variant every "
    f"OPTIONAL property carries (got {style_param.get('anyOf')})",
)

# Optional arguments must accept an explicit null. Providers validate the tool
# call against this schema server-side, so a bare {"type": "number"} turns a
# model's `"start": null` habit into a hard 400 that kills the whole turn --
# which is exactly what Groq did to recut ('/start': expected number, got null).
recut_params = [t for t in OPENAI_TOOLS if t["function"]["name"] == "recut"][0][
    "function"
]["parameters"]
for optional in ("start", "end", "snap"):
    variants = recut_params["properties"][optional].get("anyOf") or []
    expect(
        {"type": "null"} in variants,
        f"recut.{optional} is optional, so it tolerates an explicit null "
        f"(got {variants})",
    )
expect(
    "number" in str(recut_params["properties"]["start"].get("anyOf")),
    "recut.start still declares its real type alongside null",
)
# Required arguments must NOT be widened: there, null is a genuine error and
# swallowing it would hide a broken call instead of surfacing it.
clip_id_param = recut_params["properties"]["clip_id"]
expect(
    {"type": "null"} not in (clip_id_param.get("anyOf") or []),
    "recut.clip_id is REQUIRED, so null is still rejected rather than widened",
)
expect(
    clip_id_param.get("type") == "string",
    "a required property is left exactly as TOOL_SCHEMAS declared it",
)

# ...and the dispatch side of the same contract: null on an optional argument
# must reach the handler as "omitted", or a non-None default is destroyed.
expect(
    _drop_null_optionals("recut", {"clip_id": "c1", "start": 3.0, "end": None})
    == {"clip_id": "c1", "start": 3.0},
    "a null optional is stripped before the handler sees it",
)
expect(
    "snap" not in _drop_null_optionals("recut", {"clip_id": "c1", "snap": None}),
    "a null `snap` is stripped, so recut's snap=True default survives "
    "(passing None through would silently disable boundary snapping)",
)
expect(
    _drop_null_optionals("update_audio", {"clip_id": "c1", "source_track": None})
    == {"clip_id": "c1", "source_track": None},
    "a null in a REQUIRED slot is left in place for the handler to reject",
)

print("\n=== chat model picker ===")
# The picker is an ALLOW-LIST, not a passthrough: nothing a caller types may
# reach a provider as a model id.
expect(
    resolve_model_choice(None) is None and resolve_model_choice("") is None,
    "omitted / empty means 'use the configured chain', not an error",
)
for bogus in ("gpt-4", "../../etc/passwd", "groq:made-up-model", "qwen:qwen-plus"):
    try:
        resolve_model_choice(bogus)
        expect(False, f"{bogus!r} was accepted -- allow-list is not enforced")
    except InvalidRequest:
        expect(True, f"{bogus!r} is refused rather than passed to a provider")
expect(
    all(c.key.startswith(c.provider + ":") for c in CHAT_MODEL_CHOICES),
    "every choice key names the tier it belongs to",
)
_parked = {p.name for p in PARKED_PROVIDERS}
expect(
    not any(c.provider in _parked for c in CHAT_MODEL_CHOICES),
    "a PARKED tier never appears in the picker -- it would 'work' by silently "
    "falling through to a different provider than the one named",
)

# A choice must reorder the chain, not just rewrite the head tier's model id:
# rewriting alone would send a Gemini id to whatever tier happens to lead.
_gem = [c for c in CHAT_MODEL_CHOICES if c.provider == "gemini"]
if _gem:
    _chain = chain_for_choice(_gem[0])
    expect(_chain[0].name == "gemini", "the chosen tier leads the chain")
    expect(_chain[0].model == _gem[0].model, "...carrying the chosen model id")
    expect(
        {c.name for c in _chain} == {c.name for c in PROVIDER_CHAIN},
        "the other tiers stay in the chain as fallback -- picking a model does "
        "not cost the user their resilience",
    )
    expect(
        len({c.name for c in _chain}) == len(_chain),
        "the chosen tier is not duplicated into the tail",
    )
expect(
    [c.name for c in chain_for_choice(None)] == [c.name for c in PROVIDER_CHAIN],
    "no choice leaves the configured chain exactly as it is",
)
expect(
    style_param["description"] == by_name["update_captions"]["input_schema"]["properties"]["style"]["description"],
    "normalisation leaves the property description untouched",
)
expect(
    "bold_punch" in style_param["description"],
    "the caption schema still names the real presets after translation",
)

# Translation must be a pure function of TOOL_SCHEMAS, with no hand-kept copy.
again = to_openai_tools()
expect(again == OPENAI_TOOLS, "to_openai_tools is deterministic")
custom = to_openai_tools([{"name": "x", "description": "d", "input_schema": {}}])
expect(
    custom[0]["function"]["parameters"] == {"type": "object", "properties": {}},
    "an empty input_schema still produces a valid object schema",
)
expect(
    "TOOL_SCHEMAS" in LLM_SOURCE and '"name": "recut"' not in LLM_SOURCE,
    "schemas are derived from TOOL_SCHEMAS, not duplicated by hand",
)


# ==========================================================================
print("\n=== dispatch table ===")
# ==========================================================================

sess = FakeSession(tmp / "disp")
dispatch = build_dispatch(sess)
expect(set(dispatch) == want_names, "dispatch keys == TOOL_SCHEMAS names, exactly")
expect(
    dispatch["recut"] == sess.recut and dispatch["adjust_pacing"] == sess.adjust_pacing,
    "dispatch entries are the session's own bound methods",
)
expect(
    "getattr(session" not in LLM_SOURCE and "getattr(self.session" not in LLM_SOURCE,
    "a model-supplied tool name never reaches getattr() on the session",
)
expect(
    MUTATING_TOOLS == {
        "recut", "update_captions", "update_audio", "adjust_pacing", "set_framing",
        "place_image_overlay", "remove_image_overlay",
    },
    "the mutating set is exactly the seven clip-changing tools -- every one of "
    "them is followed by the Python compliance check, so a tool missing from "
    "here is an edit nobody verified",
)
expect(
    MUTATING_TOOLS < want_names,
    "every mutating tool is a real declared tool",
)


# ==========================================================================
print("\n=== compliance is never self-reported ===")
# ==========================================================================

# `llm_client` must reach the guardrail through the tools.py wrapper only.
for banned in (
    "from .compliance",
    "from clipper.compliance",
    "import compliance",
    "check_compliance(",
):
    expect(banned not in LLM_SOURCE, f"llm_client.py does not use {banned!r}")
expect(
    "check_requirement_compliance" in LLM_SOURCE,
    "llm_client.py does call the tools.py compliance wrapper",
)

# A brief REQUIRING on-screen text, captions turned off -> the renderer
# verifiably did not burn it -> FAIL, not MANUAL. This is the exact scenario
# the guardrail exists for.
sess = FakeSession(tmp / "viol", text_burned=False)
client_script = [
    FakeResponse(FakeMessage(tool_calls=[
        FakeToolCall("call_1", "update_captions",
                     json.dumps({"clip_id": "candidate_01", "enabled": False})),
    ])),
    # The model then lies about the outcome. It must not matter.
    FakeResponse(FakeMessage(content="Done - captions off and the clip is fully compliant.")),
]
eng = engine_for(sess, client_script)
res = eng.run_turn("turn the captions off on candidate_01", campaign_id="viol")

expect(len(res.compliance) == 1, f"exactly one compliance entry for one edit (got {len(res.compliance)})")
entry = res.compliance[0]
expect(entry.status == "violations", f"status is 'violations' (got {entry.status!r})")
expect(
    "Required on-screen text" in entry.violations,
    f"the real violation is named (got {entry.violations})",
)
osd = [r for r in entry.report["results"] if r["element"] == "Required on-screen text"][0]
expect(
    osd["status"] == Status.FAIL.value,
    f"tri-state preserved through the engine: FAIL, not MANUAL (got {osd['status']})",
)
expect(entry.report["compliant"] is False, "the verbatim report says non-compliant")
expect(
    entry.report == sess.check_requirement_compliance(clip_id="candidate_01").compliance,
    "the report rides through verbatim -- ComplianceReport.to_dict(), unedited",
)
expect(
    "fully compliant" in res.reply,
    "the model's prose is passed through unaltered (we do not censor it)...",
)
expect(
    res.compliance[0].status == "violations",
    "...but the compliance array is Python's answer, not the model's",
)
expect(res.clips_changed == ["candidate_01"], f"clips_changed records the edit (got {res.clips_changed})")
expect(
    ("check_requirement_compliance", {"clip_id": "candidate_01"}) in sess.calls,
    "the tools.py compliance wrapper was actually invoked, in Python",
)

# ...and the verdict rode inside the tool result the model received.
msgs = tool_msgs(eng._client)
expect(len(msgs) == 1, "one tool reply was sent back")
payload = json.loads(msgs[0]["content"])
expect(msgs[0]["role"] == "tool" and msgs[0]["tool_call_id"] == "call_1",
       "OpenAI-style tool reply: role=tool with tool_call_id")
expect("compliance_check" in payload,
       "the compliance verdict is embedded in the edit's own tool result")
expect(payload["compliance_check"]["status"] == "violations",
       "the model cannot receive the edit without seeing the violation")
expect("GUARDRAIL" in payload.get("guardrail_notice", ""),
       "the tool result tells the model not to claim compliance")
expect("VIOLATES" in payload["guardrail_notice"],
       "the notice states the violation in words the model cannot miss")

# Flagged, never blocked: the edit itself still succeeded.
expect(res.tool_calls[0].ok is True, "the violating edit was carried out, not refused")
expect(res.tool_calls[0].mutating is True, "the edit is marked as mutating")
expect(payload["ok"] is True, "the tool result still reports success -- flag, don't block")

# The clean case.
sess = FakeSession(tmp / "clean", text_burned=True)
eng = engine_for(sess, [
    FakeResponse(FakeMessage(tool_calls=[
        FakeToolCall("c1", "adjust_pacing",
                     json.dumps({"clip_id": "candidate_01", "cut_frequency": "tighter"})),
    ])),
    FakeResponse(FakeMessage(content="Tightened.")),
])
res = eng.run_turn("tighten candidate_01", campaign_id="clean")
expect(res.compliance[0].status == "clean", f"no violations -> 'clean' (got {res.compliance[0].status})")
expect(res.compliance[0].violations == [], "clean means no violations listed")
expect(
    any(r["status"] == Status.MANUAL.value for r in res.compliance[0].report["results"]),
    "MANUAL items still ride along in the report -- clean is not 'all ticked'",
)
expect(
    "MANUAL" in json.loads(tool_msgs(eng._client)[0]["content"])["guardrail_notice"],
    "even on a clean result the model is told MANUAL items are not passed",
)

# A compliance check that cannot run must never read as a pass.
sess = FakeSession(tmp / "unrun", compliance_ok=False)
eng = engine_for(sess, [
    FakeResponse(FakeMessage(tool_calls=[
        FakeToolCall("c1", "recut", json.dumps({"clip_id": "candidate_01", "start": 3})),
    ])),
    FakeResponse(FakeMessage(content="Recut.")),
])
res = eng.run_turn("recut candidate_01", campaign_id="unrun")
expect(len(res.compliance) == 1, "a failed check still emits an entry -- absence never reads as a pass")
expect(res.compliance[0].status == "unverified", f"status is 'unverified' (got {res.compliance[0].status})")
expect(bool(res.compliance[0].error), "the entry carries why the check could not run")
expect(res.compliance[0].report is None, "no report is invented when the check did not run")
expect(
    "UNKNOWN" in json.loads(tool_msgs(eng._client)[0]["content"])["guardrail_notice"],
    "the model is told compliance is unknown, not that it passed",
)

# Same, when the check raises outright.
sess = FakeSession(tmp / "boom", compliance_raises=True)
eng = engine_for(sess, [
    FakeResponse(FakeMessage(tool_calls=[
        FakeToolCall("c1", "update_audio",
                     json.dumps({"clip_id": "candidate_02", "source_track": "source"})),
    ])),
    FakeResponse(FakeMessage(content="Swapped.")),
])
res = eng.run_turn("use source audio", campaign_id="boom")
expect(res.compliance[0].status == "unverified", "an exception in the check becomes 'unverified'")
expect("RuntimeError" in (res.compliance[0].error or ""), "the underlying error is named")

# A mutating tool that FAILED did not change the clip, so there is nothing to check.
sess = FakeSession(tmp / "toolfail")
sess.recut = lambda **kw: ToolResult(
    ok=False, tool="recut", message="end must be after start.", clip_id="candidate_01"
)
eng = engine_for(sess, [
    FakeResponse(FakeMessage(tool_calls=[
        FakeToolCall("c1", "recut", json.dumps({"clip_id": "candidate_01", "end": 1})),
    ])),
    FakeResponse(FakeMessage(content="That did not work.")),
])
res = eng.run_turn("bad recut", campaign_id="toolfail")
expect(res.tool_calls[0].ok is False, "a failed tool is reported as failed (ToolResult.ok, not an exception)")
# tools.py's `apply` swaps the finished render over the live clip file and only
# then saves state / writes the README / inspects quality. A fault in that tail
# arrives as ok=False with the clip on disk ALREADY changed, and ToolResult
# cannot distinguish that from "rejected the arguments, touched nothing". So we
# check rather than assume -- silence here would read as a pass.
expect(len(res.compliance) == 1,
       "a FAILED mutating tool still gets a Python verdict -- 'failed' does not prove 'unchanged'")
expect(res.compliance[0].after_tool_ok is False,
       "the entry records that the edit it followed did not succeed")
expect(res.compliance[0].after_tool == "recut",
       "the tool name is reported unmangled, so a client can key on it")
expect(res.clips_changed == [],
       "a failed edit is still not claimed as a completed change")
expect(("check_requirement_compliance", {"clip_id": "candidate_01"}) in sess.calls,
       "the Python check really ran after the failed edit")
_notice = json.loads(tool_msgs(eng._client)[0]["content"])["guardrail_notice"]
expect("reported FAILURE" in _notice,
       "the model is told the edit failed but the clip may still have changed")

# THE scenario the flag exists for: the edit reports failure, the clip on disk
# changed anyway, and the REQUIRED on-screen text is now gone. The verdict must
# be a real 'violations', not a soothing 'clean', and it must be paired with
# after_tool_ok=False so the caller knows the edit did not complete cleanly.
sess = FakeSession(tmp / "toolfail_viol", text_burned=False)
sess.update_captions = lambda **kw: ToolResult(
    ok=False, tool="update_captions",
    message="Unexpected OSError: disk full while writing README",
    clip_id="candidate_01",
)
eng = engine_for(sess, [
    FakeResponse(FakeMessage(tool_calls=[
        FakeToolCall("c1", "update_captions",
                     json.dumps({"clip_id": "candidate_01", "enabled": False})),
    ])),
    FakeResponse(FakeMessage(content="That failed, so nothing changed.")),
])
res = eng.run_turn("captions off", campaign_id="toolfail_viol")
expect(res.tool_calls[0].ok is False, "the edit is reported as failed")
expect(len(res.compliance) == 1, "a failed edit that may have landed still gets a verdict")
expect(res.compliance[0].status == "violations",
       f"the verdict is the real one -- VIOLATIONS, not a soothing 'clean' "
       f"(got {res.compliance[0].status!r})")
expect("Required on-screen text" in res.compliance[0].violations,
       "the REQUIRED element that is now missing is named")
expect(res.compliance[0].after_tool_ok is False,
       "and it is paired with after_tool_ok=False")
_p = json.loads(tool_msgs(eng._client)[0]["content"])
expect(_p["compliance_check"]["status"] == "violations",
       "the model receives the violation even though the tool said it failed")
expect("reported FAILURE" in _p["guardrail_notice"] and "VIOLATES" in _p["guardrail_notice"],
       "the guardrail notice states both the failure and the violation")
expect("nothing changed" in res.reply,
       "the model's (wrong) prose is passed through unaltered...")
expect(res.compliance[0].status == "violations",
       "...but Python's answer is the one in the compliance array")

# A successful mutation is still marked as such -- the flag is not always False.
sess = FakeSession(tmp / "okflag", text_burned=True)
eng = engine_for(sess, [
    FakeResponse(FakeMessage(tool_calls=[
        FakeToolCall("c1", "recut", json.dumps({"clip_id": "candidate_01", "start": 1})),
    ])),
    FakeResponse(FakeMessage(content="Recut.")),
])
res = eng.run_turn("recut", campaign_id="okflag")
expect(res.compliance[0].after_tool_ok is True, "a successful edit's verdict is marked ok")

# A successful mutation that somehow reports no clip id still cannot pass
# silently -- there is nothing to check, so the entry says so.
sess = FakeSession(tmp / "noclip")
sess.adjust_pacing = lambda **kw: ToolResult(
    ok=True, tool="adjust_pacing", message="done", clip_id=""
)
eng = engine_for(sess, [
    FakeResponse(FakeMessage(tool_calls=[
        FakeToolCall("c1", "adjust_pacing", json.dumps({"cut_frequency": "tighter"})),
    ])),
    FakeResponse(FakeMessage(content="Tightened.")),
])
res = eng.run_turn("tighten it", campaign_id="noclip")
expect(len(res.compliance) == 1, "an untargetable edit still emits a compliance entry")
expect(res.compliance[0].status == "unverified",
       "an edit with no clip id is 'unverified', never an implicit pass")
expect(
    "compliance_check" in json.loads(tool_msgs(eng._client)[0]["content"]),
    "the model is still told the verdict could not be produced",
)

# The model asking for the check itself still routes through Python.
sess = FakeSession(tmp / "explicit", text_burned=False)
eng = engine_for(sess, [
    FakeResponse(FakeMessage(tool_calls=[
        FakeToolCall("c1", "check_requirement_compliance",
                     json.dumps({"clip_id": "candidate_01"})),
    ])),
    FakeResponse(FakeMessage(content="Here you go.")),
])
res = eng.run_turn("is candidate_01 compliant?", campaign_id="explicit")
expect(len(res.compliance) == 1, "a model-requested check also lands in the response's compliance array")
expect(res.compliance[0].after_tool == "check_requirement_compliance",
       "the entry says which tool produced it")
expect(res.compliance[0].status == "violations", "the read-only check reports the same violation")
expect(res.clips_changed == [], "a read-only check does not claim the clip changed")

expect(COMPLIANCE_STATUSES == {"clean", "violations", "unverified"},
       "the status set is closed and exactly three values")
try:
    ComplianceEntry(clip_id="c", status="probably_fine")
    expect(False, "an out-of-set status is rejected")
except ValueError as exc:
    expect("not one of" in str(exc), "an out-of-set compliance status raises")


# ==========================================================================
print("\n=== tool-call handling (OpenAI conventions) ===")
# ==========================================================================

sess = FakeSession(tmp / "args", text_burned=True)
eng = engine_for(sess, [
    FakeResponse(FakeMessage(tool_calls=[
        FakeToolCall("c1", "recut", "{not json at all"),
    ])),
    # The model corrects itself on the next round-trip.
    FakeResponse(FakeMessage(tool_calls=[
        FakeToolCall("c2", "recut", json.dumps({"clip_id": "candidate_01", "start": 2.0})),
    ])),
    FakeResponse(FakeMessage(content="Fixed and recut.")),
])
res = eng.run_turn("recut it", campaign_id="args")
expect(res.tool_calls[0].ok is False, "malformed arguments JSON is a failed call, not a crash")
expect("not valid JSON" in (res.tool_calls[0].error or ""), "the parse error is recorded")
first_reply = json.loads(
    [m for m in eng._client.requests[1]["messages"] if m.get("role") == "tool"][0]["content"]
)
expect(first_reply["ok"] is False and "hint" in first_reply,
       "the parse error is handed back to the model as a tool message so it can retry")
expect(res.tool_calls[1].ok is True, "the model's corrected retry runs normally")
expect(res.reply == "Fixed and recut.", "the turn still completes")
expect(any("not valid JSON" in w for w in res.warnings), "the parse failure is surfaced as a warning")

sess = FakeSession(tmp / "unknown")
eng = engine_for(sess, [
    FakeResponse(FakeMessage(tool_calls=[
        FakeToolCall("c1", "delete_everything", json.dumps({"clip_id": "candidate_01"})),
    ])),
    FakeResponse(FakeMessage(content="Sorry.")),
])
res = eng.run_turn("go wild", campaign_id="unknown")
expect(res.tool_calls[0].ok is False, "an invented tool name does not execute")
expect("unknown tool" in (res.tool_calls[0].error or ""), "the invented name is reported")
reply = json.loads(tool_msgs(eng._client)[0]["content"])
expect(sorted(reply["available_tools"]) == sorted(want_names),
       "the model is told which tools actually exist")
expect(sess.calls == [], "no session method was invoked for an unknown tool name")

# Non-object arguments.
sess = FakeSession(tmp / "notobj")
eng = engine_for(sess, [
    FakeResponse(FakeMessage(tool_calls=[FakeToolCall("c1", "recut", '"candidate_01"')])),
    FakeResponse(FakeMessage(content="ok")),
])
res = eng.run_turn("x", campaign_id="notobj")
expect(res.tool_calls[0].ok is False, "a JSON string instead of an object is rejected")
expect(sess.calls == [], "no tool ran on non-object arguments")

# Serialised execution, and parallel tool calls switched off upstream too.
sess = FakeSession(tmp / "serial", text_burned=True)
eng = engine_for(sess, [
    FakeResponse(FakeMessage(tool_calls=[
        FakeToolCall("c1", "recut", json.dumps({"clip_id": "candidate_01", "start": 1.0})),
        FakeToolCall("c2", "adjust_pacing",
                     json.dumps({"clip_id": "candidate_01", "cut_frequency": "tighter"})),
    ])),
    FakeResponse(FakeMessage(content="Both done.")),
])
res = eng.run_turn("recut then tighten", campaign_id="serial")
expect([t.name for t in res.tool_calls] == ["recut", "adjust_pacing"],
       "multiple tool calls execute strictly in the order given")
order = [c[0] for c in sess.calls]
expect(
    order == ["recut", "check_requirement_compliance", "adjust_pacing", "check_requirement_compliance"],
    f"each edit is followed immediately by its own check, serially (got {order})",
)
expect(len(res.compliance) == 2, "one compliance entry per successful edit, chronological")
expect(res.clips_changed == ["candidate_01"], "clips_changed is deduped")
expect(eng._client.requests[0].get("parallel_tool_calls") is False,
       "parallel tool calls are disabled upstream as well -- edits race on clip_state.json")
expect(eng._client.requests[0]["model"] == CHAT_MODEL, "the request uses the model constant")
expect(eng._client.requests[0]["tools"] == OPENAI_TOOLS, "the translated schemas are what is sent")
expect(eng._client.requests[0]["messages"][0]["role"] == "system", "a system prompt leads every request")

# Iteration cap: reported honestly, never silently truncated.
sess = FakeSession(tmp / "cap", text_burned=True)
loop_response = lambda: FakeResponse(FakeMessage(tool_calls=[
    FakeToolCall("cN", "list_alternate_moments", "{}"),
]))
eng = engine_for(sess, [loop_response] * 10, max_iterations=3)
res = eng.run_turn("loop forever", campaign_id="cap")
expect(res.truncated is True, "hitting the round-trip cap sets truncated")
expect(len(eng._client.requests) == 3, f"the cap is honoured (got {len(eng._client.requests)} requests)")
expect(any("stopped after 3" in w for w in res.warnings), "the cap is stated in warnings, not hidden")
expect("stopped after 3" in res.reply, "the user is told the turn was cut short")

# Usage accounting.
expect(res.usage.get("requests") == 3, f"usage counts requests (got {res.usage.get('requests')})")
expect(res.usage.get("total_tokens") == 45, f"token usage accumulates across round-trips (got {res.usage})")


# ==========================================================================
print("\n=== provider tool-call extensions survive the round trip ===")
# ==========================================================================
#
# Found by LIVE testing, invisible to a single-round-trip mock: Gemini's
# OpenAI-compat layer attaches `extra_content.google.thought_signature` to
# every tool call and 400s the NEXT request if the assistant message we echo
# back is missing it. Flattening it away broke every multi-step tool
# conversation on that tier.


class ExtraToolCall(FakeToolCall):
    def __init__(self, call_id, name, arguments, extra):
        super().__init__(call_id, name, arguments)
        self.extra_content = extra


_sig = {"google": {"thought_signature": "EtUCCtICARFNMg-not-a-real-signature"}}
flat = llm_client._message_to_dict(
    FakeMessage(tool_calls=[ExtraToolCall("c1", "recut", "{}", _sig)])
)
expect(flat["tool_calls"][0].get("extra_content") == _sig,
       "a provider's tool-call extension is preserved verbatim when flattened")
expect(json.loads(json.dumps(flat))["tool_calls"][0]["extra_content"] == _sig,
       "...and is JSON-safe, so it survives chat_history.json round-tripping")

plain = llm_client._message_to_dict(
    FakeMessage(tool_calls=[FakeToolCall("c1", "recut", "{}")])
)
expect("extra_content" not in plain["tool_calls"][0],
       "a provider that sends no extensions gets no invented key")
expect(set(plain["tool_calls"][0]) == {"id", "type", "function"},
       "the standard OpenAI shape is unchanged for providers without extensions")

# The extension must reach the wire on the FOLLOW-UP request, which is the
# request Gemini was rejecting.
sess = FakeSession(tmp / "extras", text_burned=True)
eng = engine_for(sess, [
    FakeResponse(FakeMessage(tool_calls=[
        ExtraToolCall("c1", "adjust_pacing",
                      json.dumps({"clip_id": "candidate_01",
                                  "cut_frequency": "tighter"}), _sig)])),
    FakeResponse(FakeMessage(content="Tightened.")),
])
eng.run_turn("tighten it", campaign_id="extras")
replayed = [m for m in eng._client.requests[1]["messages"]
            if m.get("role") == "assistant" and m.get("tool_calls")]
expect(replayed and replayed[0]["tool_calls"][0].get("extra_content") == _sig,
       "the extension is echoed back on the next round-trip, not dropped")

# An SDK object rather than a plain dict must also flatten cleanly.
class _SigObj:
    def __init__(self): self.google = {"thought_signature": "abc"}


obj_flat = llm_client._message_to_dict(
    FakeMessage(tool_calls=[ExtraToolCall("c1", "recut", "{}", _SigObj())])
)
expect(isinstance(obj_flat["tool_calls"][0].get("extra_content"), dict),
       "an SDK object extension is converted to plain JSON-safe data")
expect(llm_client._as_plain({"a": [1, "x", None]}) == {"a": [1, "x", None]},
       "_as_plain leaves plain data alone")


# ==========================================================================
print("\n=== response contract ===")
# ==========================================================================

sess = FakeSession(tmp / "shape", text_burned=False)
eng = engine_for(sess, [
    FakeResponse(FakeMessage(tool_calls=[
        FakeToolCall("c1", "update_captions",
                     json.dumps({"clip_id": "candidate_01", "enabled": False})),
    ])),
    FakeResponse(FakeMessage(content="Captions off.")),
])
res = eng.run_turn("captions off", campaign_id="shape")
body = res.to_dict()
for key in (
    "campaign_id", "reply", "tool_calls", "compliance", "clips_changed",
    "warnings", "usage", "truncated", "model",
    # added by the provider chain -- nothing above was renamed or removed
    "provider", "provider_label", "provider_fallback", "provider_chain",
    # added after the dashboard build -- again purely additive
    "compliance_ran", "edits_executed", "compliance_complete", "partial",
):
    expect(key in body, f"response carries {key!r}")
expect(body["campaign_id"] == "shape", "campaign_id echoes back")
expect(body["model"] == CHAT_MODEL, "the response names the model that answered")
expect(body["provider"] == PRIMARY_PROVIDER.name
       and body["provider_fallback"] is False,
       f"the primary answering is reported as the primary, not as a fallback "
       f"(got {body['provider']!r}, fallback={body['provider_fallback']})")
expect(
    [a["outcome"] for a in body["provider_chain"]] == ["answered", "answered"],
    "the attempt log has one entry per round-trip, all answered by one tier",
)
expect(
    {a["provider"] for a in body["provider_chain"]} == {PRIMARY_PROVIDER.name},
    "no tier other than the primary was consulted",
)
expect(
    set(body["provider_chain"][0]) == {
        "provider", "label", "model", "outcome", "detail", "model_source",
        "attempts",
    },
    "provider_chain entries have a fixed key set",
)
expect(body["provider_chain"][0]["model_source"] == "default",
       "a tier using its built-in default id says so")
expect(isinstance(json.dumps(body), str), "the whole response is JSON-serialisable")
expect(
    set(body["tool_calls"][0]) == {
        "id", "name", "arguments", "ok", "message", "clip_id", "mutating",
        "error", "warnings",
    },
    "tool_calls entries have a fixed key set",
)
expect(
    set(body["compliance"][0]) == {
        "clip_id", "status", "after_tool", "violations", "report", "error",
        "after_tool_ok",
    },
    "compliance entries have a fixed key set",
)
expect(
    all(c["status"] in COMPLIANCE_STATUSES for c in body["compliance"]),
    "every status is inside the closed set",
)
expect(
    any("snapped" in w for w in body["warnings"]),
    "tool-level warnings are lifted into the turn's warnings",
)
expect(ChatTurnResult(campaign_id="x").to_dict()["compliance"] == [],
       "a turn with no edits has an empty compliance array, not a fabricated pass")
expect(ToolCallRecord(id="i", name="n").to_dict()["ok"] is False,
       "a tool record defaults to not-ok")


# ==========================================================================
print("\n=== system prompt ===")
# ==========================================================================

prompt = build_system_prompt(FakeSession(tmp / "prompt"))
expect("Acme Launch" in prompt, "the campaign is named")
expect("candidate_01" in prompt, "the available clip ids are listed")
expect("BUY NOW" in prompt, "the REQUIRED on-screen text is stated")
expect("9:16" in prompt or "9x16" in prompt.replace(":", "x"), "the REQUIRED aspect ratio is stated")
expect(
    "Does NOT add internal jump cuts or change playback speed." in prompt,
    "adjust_pacing's scope limit is restated to the model verbatim",
)
expect(
    "Never tell the user a clip is" in prompt,
    "the model is told it does not get to assert compliance",
)
expect(
    "never post" in prompt.lower() and "submit" in prompt.lower(),
    "the never-post/never-submit boundary is in the prompt",
)
for banned in ("auto-post", "auto-submit", "scrape", "download the video"):
    expect(banned not in prompt.lower(), f"the prompt does not invite {banned!r}")


# ==========================================================================
print("\n=== chat history store ===")
# ==========================================================================

hist_dir = tmp / "hist"
hist_dir.mkdir()
store = ChatHistoryStore(hist_dir / "chat_history.json")
store.messages = [
    {"role": "user", "content": "hi"},
    {"role": "assistant", "content": "", "tool_calls": [
        {"id": "c1", "type": "function",
         "function": {"name": "recut", "arguments": "{}"}}]},
    {"role": "tool", "tool_call_id": "c1", "content": "{}"},
    {"role": "assistant", "content": "done"},
]
store.save()
expect(store.path.is_file(), "history saves to <campaign>/output/chat_history.json")
expect(not store.path.with_suffix(".json.tmp").exists(),
       "atomic write-then-replace leaves no .tmp behind")
saved = json.loads(store.path.read_text(encoding="utf-8"))
expect(saved["format_version"] == 1, "history carries a format_version, like clip_state.json")
expect(saved["model"] == CHAT_MODEL, "history records which model wrote it")

back = ChatHistoryStore.load(hist_dir)
expect(back.load_note is None, "a clean history loads without a note")
expect(len(back.messages) == 4, "every message round-trips")
expect(back.messages[1]["tool_calls"][0]["id"] == "c1", "assistant tool_calls survive the round trip")

broken_dir = tmp / "hist_broken"
broken_dir.mkdir()
(broken_dir / "chat_history.json").write_text("{not json", encoding="utf-8")
broken = ChatHistoryStore.load(broken_dir)
expect(broken.messages == [] and broken.load_note,
       "a corrupt history starts fresh and says so, rather than taking the chat down")

ver_dir = tmp / "hist_version"
ver_dir.mkdir()
(ver_dir / "chat_history.json").write_text(
    json.dumps({"format_version": 99, "messages": [{"role": "user", "content": "x"}]}),
    encoding="utf-8",
)
old = ChatHistoryStore.load(ver_dir)
expect(old.messages == [] and "different version" in (old.load_note or ""),
       "a future format_version starts fresh with a note")

orphan_dir = tmp / "hist_orphan"
orphan_dir.mkdir()
(orphan_dir / "chat_history.json").write_text(
    json.dumps({"format_version": 1, "messages": [
        {"role": "tool", "tool_call_id": "x", "content": "{}"},
        {"role": "user", "content": "hello"},
    ]}),
    encoding="utf-8",
)
orphaned = ChatHistoryStore.load(orphan_dir)
expect(orphaned.messages[0]["role"] == "user",
       "a history left starting mid-turn by a crash is repaired to a user boundary")
expect("orphan" in (orphaned.load_note or "").lower(), "the repair is noted, not silent")

# The engine persists the transcript across turns.
sess = FakeSession(tmp / "persist", text_burned=True)
h = ChatHistoryStore(sess.output_dir / "chat_history.json")
ChatEngine(sess, h, FakeClient([FakeResponse(FakeMessage(content="one"))])).run_turn("a")
h2 = ChatHistoryStore.load(sess.output_dir)
expect([m["role"] for m in h2.messages] == ["user", "assistant"],
       "a completed turn is persisted for the next one")
eng2 = ChatEngine(sess, h2, FakeClient([FakeResponse(FakeMessage(content="two"))]))
eng2.run_turn("b")
expect(len(eng2._client.requests[0]["messages"]) == 4,
       "the second turn replays system + prior turn + the new message")

# A provider blow-up mid-turn must not lose an edit already made.
sess = FakeSession(tmp / "crash", text_burned=True)
h = ChatHistoryStore(sess.output_dir / "chat_history.json")


class ExplodingClient(FakeClient):
    def create(self, **kwargs):
        self.requests.append(kwargs)
        if len(self.requests) == 1:
            return FakeResponse(FakeMessage(tool_calls=[
                FakeToolCall("c1", "recut", json.dumps({"clip_id": "candidate_01"}))]))
        raise RuntimeError("connection reset")


eng = ChatEngine(sess, h, ExplodingClient([]))
try:
    eng.run_turn("recut it")
    expect(False, "an upstream failure propagates")
except llm_client.UpstreamFailure as exc:
    expect("connection reset" in str(exc), "an unclassified SDK error becomes UpstreamFailure (502)")
    # ...and the turn that already happened is NOT discarded with it.
    expect(exc.partial is not None,
           "a turn that failed after an edit carries the partial result out on the exception")
    expect(exc.partial["clips_changed"] == ["candidate_01"],
           "the caller can see which clip was mutated before the failure")
    expect(len(exc.partial["compliance"]) == 1,
           "the Python compliance verdict reaches the caller on the 502 path")
    expect("already been rendered to disk" in exc.partial_notice,
           "the error message itself says an edit landed")
    expect("Nothing was rolled back" in exc.partial_notice,
           "and that nothing was rolled back")
saved = ChatHistoryStore.load(sess.output_dir)
expect(any(m["role"] == "tool" for m in saved.messages),
       "the edit that did happen is still in the saved transcript after the crash")


# ==========================================================================
print("\n=== history trimming (whole turns only) ===")
# ==========================================================================


def turn(n, with_tools=True):
    out = [{"role": "user", "content": f"u{n}"}]
    if with_tools:
        out.append({"role": "assistant", "content": "", "tool_calls": [
            {"id": f"c{n}", "type": "function",
             "function": {"name": "recut", "arguments": "{}"}}]})
        out.append({"role": "tool", "tool_call_id": f"c{n}", "content": "{}"})
    out.append({"role": "assistant", "content": f"a{n}"})
    return out


convo = [m for n in range(6) for m in turn(n)]
expect(len(convo) == 24, "six four-message turns")
kept, note = trim_history(convo, max_messages=10)
expect(len(kept) <= 10, f"trimmed to the cap (got {len(kept)})")
expect(kept[0]["role"] == "user", "the kept history starts on a user turn boundary")
expect(bool(note), "trimming is reported, never silent")

# The property that actually matters: no tool reply is left without the
# assistant tool_calls message that produced it.
open_calls = set()
orphans = []
for m in kept:
    if m["role"] == "assistant":
        for c in m.get("tool_calls", []):
            open_calls.add(c["id"])
    if m["role"] == "tool" and m["tool_call_id"] not in open_calls:
        orphans.append(m["tool_call_id"])
expect(orphans == [], f"no tool reply was orphaned from its tool call (orphans: {orphans})")

kept, note = trim_history(convo, max_messages=100)
expect(kept == convo and note is None, "a short history is left alone")

single = turn(0)
kept, note = trim_history(single, max_messages=2)
expect(kept == single and "kept whole" in (note or ""),
       "a single oversized turn is kept whole rather than split mid-turn")

kept, note = trim_history([{"role": "assistant", "content": "x"}] * 5, max_messages=2)
expect(len(kept) == 5 and "no user-turn boundary" in (note or ""),
       "with no legal cut point, nothing is cut and it says so")


# ==========================================================================
print("\n=== campaign_id validation (path traversal) ===")
# ==========================================================================

camp_root = tmp / "campaigns"
(camp_root / "acme-launch").mkdir(parents=True)
(camp_root / "acme.2").mkdir()
(tmp / "secret").mkdir()
(tmp / "secret" / "keys.txt").write_text("nope", encoding="utf-8")

got = resolve_campaign_dir("acme-launch", camp_root)
expect(got == (camp_root / "acme-launch").resolve(), "a valid id resolves to its folder")
expect(resolve_campaign_dir("acme.2", camp_root).name == "acme.2", "dots inside a name are fine")

for bad in [
    "..", "../secret", "../../etc/passwd", "..\\secret", "a/b", "a\\b",
    "/etc/passwd", "C:\\Windows", ".hidden", "_template", "", "   ",
    " acme-launch", "acme-launch ", "acme.", "%2e%2e/secret", "acme;rm",
    "acme\x00", "a" * 100, "./acme-launch", "~", "$HOME",
]:
    try:
        resolve_campaign_dir(bad, camp_root)
        expect(False, f"rejects {bad!r}")
    except InvalidRequest:
        expect(True, f"rejects {bad!r} with 422 invalid_request")
    except CampaignNotFound:
        expect(False, f"rejects {bad!r} -- got 404, should be 422")

try:
    resolve_campaign_dir("no-such-campaign", camp_root)
    expect(False, "an unknown campaign raises")
except CampaignNotFound as exc:
    expect("no-such-campaign" in str(exc), "an unknown but well-formed id is 404, not 422")

expect(InvalidRequest.status_code == 422, "InvalidRequest -> 422")
expect(CampaignNotFound.status_code == 404, "CampaignNotFound -> 404")
expect(llm_client.CampaignNotRunnable.status_code == 409, "CampaignNotRunnable -> 409")
expect(llm_client.UpstreamRateLimited.status_code == 429, "UpstreamRateLimited -> 429")
expect(llm_client.UpstreamFailure.status_code == 502, "UpstreamFailure -> 502")
expect(LLMNotConfigured.status_code == 503, "LLMNotConfigured -> 503")


# ==========================================================================
print("\n=== upstream error classification ===")
# ==========================================================================


class RateLimitError(Exception):
    status_code = 429


class AuthenticationError(Exception):
    status_code = 401


class InternalServerError(Exception):
    """The SDK's 5xx type. Deliberately carries NO status_code attribute, so
    the transient predicate has to recognise it by class name alone."""


expect(isinstance(llm_client._classify_upstream(RateLimitError("slow down")),
                  llm_client.UpstreamRateLimited),
       "a 429 becomes UpstreamRateLimited")
expect(isinstance(llm_client._classify_upstream(AuthenticationError("bad key sk-abcdef123456")),
                  LLMNotConfigured),
       "a 401 becomes a configuration error, not a generic 502")
for _tier, _fake in FAKE_KEYS.items():
    # ALL_PROVIDERS: a parked tier's key still has to be redacted like any other.
    _cfg = {"dashscope": ALL_PROVIDERS[0], "groq": ALL_PROVIDERS[1],
            "openrouter": ALL_PROVIDERS[2], "google": ALL_PROVIDERS[3],
            "ollama": ALL_PROVIDERS[4]}[_tier]
    expect(_fake not in str(
        llm_client._classify_upstream(AuthenticationError(f"bad key {_fake}"), _cfg)),
        f"a {_tier} error echoing its key has it redacted before it reaches the client")
    expect(_fake not in str(
        llm_client._classify_upstream(RuntimeError(f"boom {_fake}"), _cfg)),
        f"...on the 502 path too, for {_tier}")
expect(isinstance(llm_client._classify_upstream(RuntimeError("boom")), llm_client.UpstreamFailure),
       "anything else becomes UpstreamFailure")
expect(
    "Groq" in str(llm_client._classify_upstream(RuntimeError("boom"), ALL_PROVIDERS[1])),
    "a classified error names the tier it came from",
)


# ==========================================================================
print("\n=== fallback predicate (quota ONLY) ===")
# ==========================================================================


class Boom(Exception):
    """A stand-in for an SDK exception, with whatever surface we need."""

    def __init__(self, message="boom", *, status_code=None, code=None, body=None):
        super().__init__(message)
        if status_code is not None:
            self.status_code = status_code
        if code is not None:
            self.code = code
        if body is not None:
            self.body = body


# --- these DO trigger a fallover -------------------------------------------
expect(is_quota_error(Boom(status_code=429)), "429 triggers fallover")
expect(is_quota_error(RateLimitError("slow down")),
       "the SDK's RateLimitError type triggers fallover even without a status")
expect(is_quota_error(Boom(status_code=402, body={
    "error": {"message": "Insufficient credit balance. Add more credits."}})),
    "402 with a credit-exhausted body triggers fallover")
expect(is_quota_error(Boom(status_code=403, body={
    "error": {"message": "You exceeded your current quota."}})),
    "403 with a quota-flavoured body triggers fallover")
expect(is_quota_error(Boom(status_code=400, code="insufficient_quota")),
       "an insufficient_quota code triggers fallover whatever the status")
expect(is_quota_error(Boom(body={"error": {"code": "allocated_quota_exceeded"}})),
       "DashScope's allocated_quota_exceeded triggers fallover")
expect(is_quota_error(Boom(status_code=429, body={
    "error": {"code": 429, "status": "RESOURCE_EXHAUSTED"}})),
    "Gemini's RESOURCE_EXHAUSTED triggers fallover")
expect(is_quota_error(Boom(body={"error": {"code": 429}})),
       "a status buried in the body is still found")
# Observed live from Ollama Cloud. Before this, an entitlement 403 was
# classified as an auth failure and told the user to go check their key.
_sub403 = Boom(status_code=403, body={
    "error": "this model requires a subscription, upgrade for access: "
             "https://ollama.com/upgrade"})
expect(is_quota_error(_sub403),
       "a 'requires a subscription' 403 is a PLAN limit -> fall through")
expect(not is_auth_error(_sub403),
       "...and is NOT blamed on the user's key, which is a different problem")

# --- these do NOT: they must surface as themselves --------------------------
expect(not is_quota_error(Boom(status_code=400, body={
    "error": {"message": "Invalid schema for function 'recut'."}})),
    "a 400 (schema bug) does NOT trigger fallover -- it surfaces as itself")
expect(not is_quota_error(Boom(status_code=401)),
       "a 401 does NOT trigger fallover -- a wrong key is not spent quota")
expect(not is_quota_error(AuthenticationError("nope")),
       "an AuthenticationError does NOT trigger fallover")
expect(not is_quota_error(Boom(status_code=500)),
       "a 500 is NOT quota -- it is retried in place first (see the 5xx section)")
expect(not is_quota_error(Boom(status_code=404)), "a 404 does NOT trigger fallover")
expect(not is_quota_error(Boom(status_code=422)), "a 422 does NOT trigger fallover")
expect(not is_quota_error(TypeError("dispatch() got an unexpected keyword")),
       "a bug in our own dispatch does NOT trigger fallover")
expect(not is_quota_error(Boom(status_code=403, body={
    "error": {"message": "This model is not available to your project."}})),
    "a plain 403 permissions problem is NOT treated as exhausted quota")
expect(not is_quota_error(llm_client.InvalidRequest("bad id")),
       "our own ChatErrors never trigger fallover")

# --- and the auth predicate is strictly disjoint from it --------------------
expect(is_auth_error(Boom(status_code=401)), "401 is an auth error")
expect(is_auth_error(AuthenticationError("bad key")), "AuthenticationError is an auth error")
expect(is_auth_error(Boom(status_code=403, body={
    "error": {"message": "This model is not available to your project."}})),
    "a plain 403 is an auth/permissions error")
expect(not is_auth_error(Boom(status_code=429)), "429 is not an auth error")
expect(not is_auth_error(Boom(status_code=403, body={
    "error": {"message": "You exceeded your current quota."}})),
    "a quota-flavoured 403 is quota, not auth -- the two never both fire")
expect(not is_auth_error(Boom(status_code=500)), "a 500 is not an auth error")
for exc in (Boom(status_code=429), Boom(status_code=401), Boom(status_code=500),
            Boom(status_code=400)):
    expect(not (is_quota_error(exc) and is_auth_error(exc)),
           f"the two predicates are disjoint for {getattr(exc, 'status_code', '?')}")

expect(LLM_SOURCE.count("def is_quota_error") == 1,
       "the fallover decision lives in exactly one named function")
expect(LLM_SOURCE.count("def is_auth_error") == 1,
       "the auth-vs-quota distinction lives in exactly one named function too")
expect("if is_quota_error(exc):" in LLM_SOURCE and "if is_auth_error(exc):" in LLM_SOURCE,
       "the router consults the predicates rather than inlining the rules")
expect("raise _classify_upstream(exc, config) from exc" in LLM_SOURCE,
       "anything that is neither quota nor auth is re-raised as itself")


# ==========================================================================
print("\n=== the chain falls over on quota, and only on quota ===")
# ==========================================================================


class QuotaClient(FakeClient):
    """Always 429s. Records nothing but the attempt."""

    def create(self, **kwargs):
        self.requests.append(kwargs)
        raise Boom("free quota exhausted", status_code=429)


class AuthFailClient(FakeClient):
    """401 whose body echoes the rejected key -- as Groq's really can.

    Deliberately a `gsk_` key, not an `sk-` one: the sk--only fixture is what
    let three tiers' formats leak past `redact()` unnoticed.
    """

    def create(self, **kwargs):
        self.requests.append(kwargs)
        raise Boom(
            '{"error":{"message":"Invalid API Key: ' + FAKE_KEYS["groq"] + '"}}',
            status_code=401,
        )


class BadRequestClient(FakeClient):
    def create(self, **kwargs):
        self.requests.append(kwargs)
        raise Boom("Invalid 'tools[0].function.parameters'", status_code=400)


def chain_engine(session, clients, chain=ALL_PROVIDERS, **kw):
    """Engine over a fixture chain.

    ALL_PROVIDERS, not PROVIDER_CHAIN: these tests exercise chain *mechanics*
    (fallover, retries, exhaustion), which need a stable multi-tier fixture and
    must not silently change shape whenever a tier is parked. Whether the
    SHIPPED chain is wired up correctly is asserted separately, against
    PROVIDER_CHAIN, in the parked-tier section.
    """
    history = ChatHistoryStore(session.output_dir / "chat_history.json")
    return ChatEngine(session, history, clients=clients, chain=chain, **kw)


# Tier 1 out of quota -> tier 2 answers, and says so.
sess = FakeSession(tmp / "fallover", text_burned=True)
tier1, tier2 = QuotaClient([]), FakeClient([FakeResponse(FakeMessage(content="Groq here."))])
eng = chain_engine(sess, {"qwen": tier1, "groq": tier2})
res = eng.run_turn("hello", campaign_id="fallover")
expect(res.provider == "groq", f"the second tier answered (got {res.provider!r})")
expect(res.model == GROQ_MODEL, f"the response names the tier's own model (got {res.model!r})")
expect(res.provider_fallback is True, "provider_fallback flags the downgrade structurally")
expect(len(tier1.requests) == 1 and len(tier2.requests) == 1,
       "each tier was asked exactly once")
expect(tier2.requests[0]["model"] == GROQ_MODEL,
       "the fallback tier is asked for its own model id, not the primary's")
expect(tier2.requests[0]["tools"] == OPENAI_TOOLS,
       "the same translated schemas go to every tier -- no per-provider fork")
expect([a.outcome for a in res.provider_chain] == ["quota_exhausted", "answered"],
       f"the attempt log is honest about why (got {[a.outcome for a in res.provider_chain]})")

# ...and a user reading only the chat text cannot miss it.
expect("Groq" in res.reply, "the reply text names the tier that answered")
expect("NOT the primary" in res.reply, "the reply text says it is not the primary")
expect(GROQ_MODEL in res.reply, "the reply text names the actual model")
expect("Groq here." in res.reply, "the model's own words are still there, not replaced")
expect(any("Groq" in w for w in res.warnings), "the downgrade is in warnings too")
expect(res.to_dict()["provider_fallback"] is True, "the downgrade is in the JSON body")

# The primary answering must NOT produce a notice -- otherwise the signal is noise.
sess = FakeSession(tmp / "primary_ok", text_burned=True)
eng = chain_engine(sess, {"qwen": FakeClient([FakeResponse(FakeMessage(content="Qwen here."))])})
res = eng.run_turn("hello", campaign_id="primary_ok")
expect(res.reply == "Qwen here.", "a primary answer is passed through with no banner")
expect(res.provider_fallback is False, "the primary is not a fallback")

# A 400 must surface as itself, never be masked by the next tier answering.
sess = FakeSession(tmp / "notquota", text_burned=True)
t1 = BadRequestClient([])
t2 = FakeClient([FakeResponse(FakeMessage(content="I should never be reached."))])
eng = chain_engine(sess, {"qwen": t1, "groq": t2})
try:
    eng.run_turn("hello", campaign_id="notquota")
    expect(False, "a 400 propagates instead of falling through")
except llm_client.UpstreamFailure as exc:
    expect("tools[0]" in str(exc), "the real 400 reaches the caller intact")
expect(t2.requests == [], "the next tier was NOT asked -- the bug is not masked")

# 401: skipped with a DISTINCT warning, never counted as spent quota.
sess = FakeSession(tmp / "authskip", text_burned=True)
t1 = AuthFailClient([])
t2 = FakeClient([FakeResponse(FakeMessage(content="Groq picked it up."))])
eng = chain_engine(sess, {"qwen": t1, "groq": t2})
res = eng.run_turn("hello", campaign_id="authskip")
expect(res.provider == "groq", "a misconfigured tier is skipped, not fatal")
expect(res.provider_chain[0].outcome == "misconfigured",
       f"a 401 is recorded as 'misconfigured', not 'quota_exhausted' "
       f"(got {res.provider_chain[0].outcome!r})")
expect(any("MISCONFIGURED" in w for w in res.warnings),
       "a rejected key gets its own distinct, visible warning")
expect(any("not exhausted quota" in w for w in res.warnings),
       "the warning says plainly that this is a key problem, not spent quota")
expect(all(FAKE_KEYS["groq"] not in w for w in res.warnings),
       "the echoed Groq key is redacted out of the warning")
_body = json.dumps(res.to_dict())
expect(all(k not in _body for k in FAKE_KEYS.values()),
       "no key material of ANY tier's shape anywhere in the 200 response body")
expect(FAKE_KEYS["groq"] not in json.dumps(
    llm_client.redact_payload(res.to_dict())),
    "and the server's final sweep is a no-op because it was already clean")
expect("Invalid API Key" in _body,
       "the actionable part of the provider's message survives redaction")

# A tier with no env var is skipped before any request is made.
with no_provider_keys():
    sess = FakeSession(tmp / "nokey", text_burned=True)
    t3 = FakeClient([FakeResponse(FakeMessage(content="OpenRouter here."))])
    # Only openrouter has an injected client; qwen and groq have neither key
    # nor client, so they must be skipped without a request.
    eng = chain_engine(sess, {"openrouter": t3})
    res = eng.run_turn("hello", campaign_id="nokey")
    expect(res.provider == "openrouter", "unconfigured tiers are skipped over")
    expect([a.outcome for a in res.provider_chain]
           == ["skipped_no_key", "skipped_no_key", "answered"],
           f"skipped before any request (got {[a.outcome for a in res.provider_chain]})")
    expect(all("DASHSCOPE_API_KEY" in a.detail or a.outcome == "answered"
               or "GROQ_API_KEY" in a.detail for a in res.provider_chain),
           "each skip says which variable was missing")

    # Chain exhaustion: one clean explicit error naming every tier.
    sess = FakeSession(tmp / "exhausted", text_burned=True)
    eng = chain_engine(sess, {
        "qwen": QuotaClient([]),
        "groq": AuthFailClient([]),
    })
    try:
        eng.run_turn("hello", campaign_id="exhausted")
        expect(False, "an exhausted chain raises")
    except ProviderChainExhausted as exc:
        text = str(exc)
        expect(exc.status_code == 503 and exc.code == "provider_chain_exhausted",
               "chain exhaustion is its own code, never a generic 500")
        for cfg in PROVIDER_CHAIN:
            expect(cfg.label in text, f"the error names the {cfg.label} tier")
        expect("out of quota" in text, "it says which tier was out of quota")
        expect("MISCONFIGURED" in text, "it distinguishes the misconfigured tier")
        expect("no key configured" in text, "it says which tiers had no key")
        # NOT `"sk-" not in text` -- that generic-prefix assertion is exactly
        # the trap that let gsk_/AIza/opaque leaks through. Check every shape.
        expect(all(k not in text for k in FAKE_KEYS.values()),
               "the exhaustion error carries no key material of any tier's shape")

    # No key ANYWHERE is a setup problem, not an exhausted chain: it keeps the
    # documented 503 llm_not_configured rather than looking like spent quota.
    sess = FakeSession(tmp / "nothingset", text_burned=True)
    eng = chain_engine(sess, {})
    try:
        eng.run_turn("hello", campaign_id="nothingset")
        expect(False, "a completely unconfigured chain raises")
    except LLMNotConfigured as exc:
        expect(exc.code == "llm_not_configured",
               "nothing configured at all is llm_not_configured, not chain exhaustion")
        expect(all(v in str(exc) for v in PROVIDER_ENV_VARS),
               "and it lists every variable the user could set")
    except ProviderChainExhausted:
        expect(False, "an unconfigured chain should be llm_not_configured")


# ==========================================================================
print("\n=== 5xx is retried with backoff, THEN falls through ===")
# ==========================================================================
#
# The one place a fall-through is preceded by a retry. Motivated by a real
# observation: Ollama Cloud returned 503 "temporarily overloaded" twice on
# gpt-oss:120b and answered normally on the third attempt. Treating that like a
# 401 -- fail fast, never retry -- threw away a tier that was about to work.
#
# The clock is mocked throughout. A suite that really slept would be slow
# enough that someone would eventually delete the retry to speed it up.


class FakeClock:
    """Records what it was asked to wait for, and waits for none of it."""

    def __init__(self):
        self.waits = []

    def __call__(self, seconds):
        self.waits.append(seconds)


# --- the predicate ---------------------------------------------------------
for _code in (500, 502, 503, 504, 529):
    expect(is_transient_server_error(Boom(status_code=_code)),
           f"{_code} is a transient server error -> retry, then fall through")
expect(is_transient_server_error(Boom(status_code=503, body={
    "error": "model 'gpt-oss:120b' is temporarily overloaded, please retry "
             "shortly or try a different model"})),
    "Ollama Cloud's real 503 body is classified as transient")
expect(is_transient_server_error(InternalServerError("upstream blew up")),
       "the SDK's InternalServerError type counts even without a status code")

expect(not is_transient_server_error(Boom(status_code=429)),
       "429 is quota, NOT transient -- it must not be retried into the ground")
expect(not is_transient_server_error(Boom(status_code=401)),
       "401 is not transient -- retrying a rejected credential cannot help")
expect(not is_transient_server_error(Boom(status_code=403, body={
    "error": {"message": "This model is not available to your project."}})),
    "a permissions 403 is not transient")
expect(not is_transient_server_error(Boom(status_code=400)),
       "a 400 is not transient -- it is our bug and must surface at once")
expect(not is_transient_server_error(Boom(status_code=404)), "404 is not transient")
expect(not is_transient_server_error(llm_client.InvalidRequest("bad id")),
       "our own ChatErrors are never transient")
expect(not is_transient_server_error(TypeError("dispatch() got a bad kwarg")),
       "a bug in our own code is not a transient upstream error")
# Three predicates, three states, no overlap anywhere.
for _exc in (Boom(status_code=429), Boom(status_code=401), Boom(status_code=403),
             Boom(status_code=500), Boom(status_code=503), Boom(status_code=400)):
    _hits = [is_quota_error(_exc), is_auth_error(_exc), is_transient_server_error(_exc)]
    expect(sum(_hits) <= 1,
           f"at most one of quota/auth/transient fires for "
           f"{getattr(_exc, 'status_code', '?')} (got {_hits})")

# --- the backoff curve -----------------------------------------------------
expect(retry_delay_s(1) == 1.0, f"first backoff is 1s (got {retry_delay_s(1)})")
expect(retry_delay_s(2) == 2.0, f"it doubles (got {retry_delay_s(2)})")
expect(retry_delay_s(3) == 4.0, "...and keeps doubling: exponential, not linear")
expect(retry_delay_s(9) == llm_client.TRANSIENT_RETRY_MAX_DELAY_S,
       "the curve is capped so more attempts cannot become minutes of dead air")
expect(retry_delay_s(0) == 0.0, "a nonsense attempt number waits, not crashes")
expect(TRANSIENT_RETRY_ATTEMPTS == 3,
       f"3 total attempts = 1 try + 2 retries (got {TRANSIENT_RETRY_ATTEMPTS})")


class FlakyClient(FakeClient):
    """5xx for the first `fails` calls, then behaves. Ollama Cloud, basically."""

    def __init__(self, script, fails=2, status=503):
        super().__init__(script)
        self.fails = fails
        self.status = status
        # Counted separately from `requests`, because the success path defers
        # to FakeClient.create, which appends to `requests` itself.
        self.attempts_made = 0

    def create(self, **kwargs):
        self.attempts_made += 1
        if self.attempts_made <= self.fails:
            self.requests.append(kwargs)
            raise Boom(
                f"model is temporarily overloaded (attempt {self.attempts_made})",
                status_code=self.status,
            )
        return super().create(**kwargs)


# 1. Retried in place, then answers. No fallover at all.
sess = FakeSession(tmp / "retry_ok", text_burned=True)
clock = FakeClock()
t1 = FlakyClient([FakeResponse(FakeMessage(content="Qwen, third time lucky."))], fails=2)
t2 = FakeClient([FakeResponse(FakeMessage(content="I should never be reached."))])
eng = chain_engine(sess, {"qwen": t1, "groq": t2}, sleep=clock)
res = eng.run_turn("hello", campaign_id="retry_ok")
expect(res.provider == "qwen", f"the same tier answered after retrying (got {res.provider!r})")
expect(res.provider_fallback is False,
       "a tier that recovered on retry is NOT a downgrade -- no banner")
expect(len(t1.requests) == 3, f"it was asked 3 times (got {len(t1.requests)})")
expect(t2.requests == [], "the next tier was never touched -- the retry was enough")
expect(res.provider_chain[0].outcome == "answered", "the outcome is 'answered'")
expect(res.provider_chain[0].attempts == 3,
       f"the attempt count is reported honestly (got {res.provider_chain[0].attempts})")
expect(res.to_dict()["provider_chain"][0]["attempts"] == 3,
       "and it reaches the caller in the JSON body")
expect("third time lucky" in res.reply, "the recovered answer is passed through")

# 2. The backoff really happened, and it really was exponential.
expect(clock.waits == [1.0, 2.0],
       f"it slept between attempts, exponentially (got {clock.waits})")
expect(eng.router.slept == [1.0, 2.0], "the router records what it waited for")
expect(any("retrying in" in n for n in eng.router.retry_notes),
       "each retry is noted rather than being invisible")
expect(any("not spent quota and not a bad key" in n for n in eng.router.retry_notes),
       "the note says plainly what a 5xx is NOT, so nobody goes key-hunting")
# Caught on a live Ollama Cloud call: the retry note was being filed under
# model_notes, so the user was told a 503 was a "MODEL DISCOVERY" event -- a
# confident wrong explanation for something that really happened.
expect(eng.router.model_notes == [],
       f"a 5xx retry is NOT a model-discovery event (got {eng.router.model_notes})")
expect(any(w.startswith("PROVIDER RETRY:") for w in res.warnings),
       "the retry is surfaced to the user under its own label")
expect(not any("MODEL DISCOVERY" in w for w in res.warnings),
       "and never under model discovery's")


# 2b. The same note produced on two round-trips is reported once, not twice.
#     Also live-observed: the de-dupe compared the bare note against a list of
#     already-prefixed warnings, so it never matched anything.
class FlakyEachRoundTrip(FakeClient):
    """One 5xx before each real answer, so both round-trips retry identically."""

    def __init__(self, script):
        super().__init__(script)
        self.n = 0

    def create(self, **kwargs):
        self.n += 1
        if self.n in (1, 3):
            self.requests.append(kwargs)
            raise Boom("temporarily overloaded", status_code=503)
        return super().create(**kwargs)


sess = FakeSession(tmp / "retry_dedupe", text_burned=False)
clock = FakeClock()
t1 = FlakyEachRoundTrip([
    FakeResponse(FakeMessage(tool_calls=[
        FakeToolCall("c1", "recut",
                     json.dumps({"clip_id": "candidate_01", "start": 2.0}))])),
    FakeResponse(FakeMessage(content="Done, with a violation.")),
])
eng = chain_engine(sess, {"qwen": t1}, sleep=clock)
res = eng.run_turn("recut candidate_01", campaign_id="retry_dedupe")
_retry_warnings = [w for w in res.warnings if w.startswith("PROVIDER RETRY:")]
expect(clock.waits == [1.0, 1.0], f"both round-trips retried (got {clock.waits})")
expect(len(_retry_warnings) == 1,
       f"an identical note across round-trips is reported ONCE "
       f"(got {len(_retry_warnings)})")
expect(len([c for c in sess.calls if c[0] == "recut"]) == 1,
       "and the edit still ran exactly once across both retries")

# 3. Still 5xx after every attempt -> NOW fall through, with its own outcome.
sess = FakeSession(tmp / "retry_exhausted", text_burned=True)
clock = FakeClock()
t1 = FlakyClient([], fails=99)
t2 = FakeClient([FakeResponse(FakeMessage(content="Groq stepped in."))])
eng = chain_engine(sess, {"qwen": t1, "groq": t2}, sleep=clock)
res = eng.run_turn("hello", campaign_id="retry_exhausted")
expect(res.provider == "groq", "an unavailable tier falls through once retries are spent")
expect(len(t1.requests) == TRANSIENT_RETRY_ATTEMPTS,
       f"it got exactly its retry budget, no more (got {len(t1.requests)})")
expect(len(clock.waits) == TRANSIENT_RETRY_ATTEMPTS - 1,
       f"n attempts means n-1 sleeps -- no pointless wait after the last "
       f"(got {len(clock.waits)})")
expect(res.provider_chain[0].outcome == "upstream_unavailable",
       f"a spent-retries 5xx is its OWN outcome (got {res.provider_chain[0].outcome!r})")
expect(res.provider_chain[0].outcome != "quota_exhausted",
       "an overloaded provider is not exhausted quota")
expect(res.provider_chain[0].outcome != "misconfigured",
       "...and it is not a rejected key either")
expect(res.provider_chain[0].attempts == TRANSIENT_RETRY_ATTEMPTS,
       "the attempt count says how hard we tried before giving up")

# 4. The user is told the truth about WHY -- and not sent after a key or a bill.
expect(any("PROVIDER UNAVAILABLE" in w for w in res.warnings),
       "an unavailable tier gets its own distinct warning")
_unavail = next(w for w in res.warnings if "PROVIDER UNAVAILABLE" in w)
expect("Nothing is wrong with your key or your quota" in _unavail,
       "the warning says there is nothing for the user to fix")
expect("no key configured" not in res.reply,
       "the fallback banner must NOT mislabel a 5xx tier as an unset key")
expect("provider errored (5xx)" in res.reply,
       f"the banner names the real reason (got {res.reply!r})")
expect(set(llm_client.OUTCOME_REASONS) == {
    "quota_exhausted", "upstream_unavailable", "misconfigured", "skipped_no_key"},
    "every non-answering outcome has a rendered reason, in one place")
for _outcome in re.findall(r'_record\(\s*config,\s*"(\w+)"', LLM_SOURCE):
    expect(_outcome in llm_client.OUTCOME_REASONS or _outcome == "answered",
           f"the router's {_outcome!r} outcome has a reason string "
           f"(otherwise it renders as a lie)")

# 5. 429 is NOT retried: a spent quota does not become unspent, and asking
#    again burns more of it. It falls over on the first attempt, as before.
sess = FakeSession(tmp / "quota_noretry", text_burned=True)
clock = FakeClock()
t1 = QuotaClient([])
t2 = FakeClient([FakeResponse(FakeMessage(content="Groq here."))])
eng = chain_engine(sess, {"qwen": t1, "groq": t2}, sleep=clock)
res = eng.run_turn("hello", campaign_id="quota_noretry")
expect(len(t1.requests) == 1, f"a 429 tier is asked ONCE, not retried (got {len(t1.requests)})")
expect(clock.waits == [], "no backoff is spent on a quota error")
expect(res.provider_chain[0].outcome == "quota_exhausted",
       "429 keeps its existing outcome -- the old rule is untouched")
expect(res.provider == "groq", "and it still falls over immediately")

# 6. 401 still fast-fails: retrying a rejected credential cannot help.
sess = FakeSession(tmp / "auth_noretry", text_burned=True)
clock = FakeClock()
t1 = AuthFailClient([])
t2 = FakeClient([FakeResponse(FakeMessage(content="Groq here."))])
eng = chain_engine(sess, {"qwen": t1, "groq": t2}, sleep=clock)
res = eng.run_turn("hello", campaign_id="auth_noretry")
expect(len(t1.requests) == 1, f"a 401 tier is asked ONCE (got {len(t1.requests)})")
expect(clock.waits == [], "no backoff is spent on an auth failure")
expect(res.provider_chain[0].outcome == "misconfigured",
       "401 keeps its distinct 'misconfigured' outcome")

# 7. A 400 is still not retried and still surfaces as itself.
sess = FakeSession(tmp / "badreq_noretry", text_burned=True)
clock = FakeClock()
t1 = BadRequestClient([])
t2 = FakeClient([FakeResponse(FakeMessage(content="never reached"))])
eng = chain_engine(sess, {"qwen": t1, "groq": t2}, sleep=clock)
try:
    eng.run_turn("hello", campaign_id="badreq_noretry")
    expect(False, "a 400 still propagates")
except llm_client.UpstreamFailure:
    expect(len(t1.requests) == 1, "a 400 is asked once -- our bug is not retried")
    expect(clock.waits == [], "and no backoff is wasted on it")
    expect(t2.requests == [], "and the next tier still never masks it")

# 8. Every tier 5xx -> a clean, explicit exhaustion error that blames the
#    providers, not the user's setup.
with no_provider_keys():
    sess = FakeSession(tmp / "all_5xx", text_burned=True)
    clock = FakeClock()
    eng = chain_engine(sess, {"qwen": FlakyClient([], fails=99),
                              "groq": FlakyClient([], fails=99)}, sleep=clock)
    try:
        eng.run_turn("hello", campaign_id="all_5xx")
        expect(False, "an all-5xx chain raises")
    except ProviderChainExhausted as exc:
        _t = str(exc)
        expect(exc.status_code == 503, "it is still a clean 503, not a generic 500")
        expect("provider errored (5xx)" in _t,
               f"the error says the providers were failing (got {_t!r})")
        expect("MISCONFIGURED" not in _t,
               "an all-5xx chain must not accuse the user's keys")
        expect(all(k not in _t for k in FAKE_KEYS.values()),
               "no key material of any tier's shape in the exhaustion error")

# 9. THE ONE THAT MATTERS: a retry must never re-run a tool. The tier makes a
#    mutating call, the edit renders, and only then does the provider start
#    5xx-ing. The retry repeats the model round-trip -- not the edit.


class ServerErrorAfterOneCall(FakeClient):
    """Answers with a real edit once, then 5xxs until its budget runs out."""

    def create(self, **kwargs):
        self.requests.append(kwargs)
        if len(self.requests) == 1:
            return FakeResponse(FakeMessage(tool_calls=[
                FakeToolCall("c1", "recut",
                             json.dumps({"clip_id": "candidate_01", "start": 2.0}))]))
        raise Boom("temporarily overloaded", status_code=503)


sess = FakeSession(tmp / "retry_noreplay", text_burned=False)
clock = FakeClock()
t1 = ServerErrorAfterOneCall([])
t2 = FakeClient([FakeResponse(FakeMessage(content="Carrying on from there."))])
eng = chain_engine(sess, {"qwen": t1, "groq": t2}, sleep=clock)
res = eng.run_turn("recut candidate_01", campaign_id="retry_noreplay")

_recuts = [c for c in sess.calls if c[0] == "recut"]
expect(len(_recuts) == 1,
       f"the edit ran EXACTLY once across 5xx retries AND the fallover "
       f"(got {len(_recuts)})")
expect(len([c for c in sess.calls if c[0] == "check_requirement_compliance"]) == 1,
       "its Python compliance check also ran exactly once")
expect(len(res.compliance) == 1, "one edit -> one verdict, not one per retry")
expect(res.compliance[0].status == "violations",
       "and the verdict survived the retries intact")
expect(res.clips_changed == ["candidate_01"], "the clip is listed once")
expect(len(t1.requests) == 1 + TRANSIENT_RETRY_ATTEMPTS,
       f"one call for the edit, then the full retry budget on the next "
       f"round-trip (got {len(t1.requests)})")
_carried = t2.requests[0]["messages"]
expect([m["role"] for m in _carried] == ["system", "user", "assistant", "tool"],
       f"the accumulated messages were carried forward, not replayed "
       f"(got {[m['role'] for m in _carried]})")


# ==========================================================================
print("\n=== a parked tier is absent, not failing -- and not a downgrade ===")
# ==========================================================================
#
# The failure mode this section exists for: park the head of the chain, and
# every single normal turn starts reporting `provider_fallback: true` with a
# "NOT the primary" banner. The user is told they are on a degraded free tier
# forever, for what is now ordinary operation -- and the one signal built to
# make real downgrades visible becomes noise they learn to scroll past.

# The SHIPPED chain, not the fixture one: this is about what actually ships.
sess = FakeSession(tmp / "parked", text_burned=True)
shipped = FakeClient([FakeResponse(FakeMessage(content="Groq, answering normally."))])
eng = chain_engine(sess, {PRIMARY_PROVIDER.name: shipped}, chain=PROVIDER_CHAIN)
res = eng.run_turn("hello", campaign_id="parked")

expect(res.provider == "groq",
       f"the head of the active chain answers (got {res.provider!r})")
expect(res.provider_fallback is False,
       "the new primary answering is NORMAL operation, not a fallback")
expect(res.to_dict()["provider_fallback"] is False,
       "...and the JSON body says so too")
expect(res.reply == "Groq, answering normally.",
       f"no banner is prepended to a primary answer (got {res.reply!r})")
expect("NOT the primary" not in res.reply,
       "the user is not told they were downgraded when they were not")
expect(not any("Qwen" in w for w in res.warnings),
       f"a parked tier produces no warning at all (got {res.warnings})")
expect([a.provider for a in res.provider_chain] == ["groq"],
       f"the parked tier is not even in the attempt log (got "
       f"{[a.provider for a in res.provider_chain]})")
expect(all(a.outcome != "misconfigured" for a in res.provider_chain),
       "a parked tier is never reported as a credentials problem")
expect(all(a.outcome != "skipped_no_key" for a in res.provider_chain),
       "...nor as a missing key, which would send the user to fix a non-problem")
expect(res.model == GROQ_MODEL, "the reported model is the active primary's")

# A parked tier is skipped BEFORE any client is built, so a bad/absent key on
# a parked tier cannot cost a request or an error.
expect(shipped.requests and len(shipped.requests) == 1,
       "exactly one provider request was made")
expect("qwen" not in eng.router._clients,
       "no client is ever constructed for a parked tier")

# And a real downgrade is still loud, so the flag has not just been disabled.
sess = FakeSession(tmp / "parked_real_fallover", text_burned=True)
eng = chain_engine(sess, {"groq": QuotaClient([]),
                          "openrouter": FakeClient([
                              FakeResponse(FakeMessage(content="OpenRouter here."))])},
                   chain=PROVIDER_CHAIN)
res = eng.run_turn("hello", campaign_id="parked_real_fallover")
expect(res.provider == "openrouter", "a genuine fallover still happens")
expect(res.provider_fallback is True,
       "a genuine downgrade is STILL flagged -- the signal is intact")
expect("NOT the primary Groq" in res.reply,
       f"and the banner names the CURRENT primary, not the parked one "
       f"(got {res.reply[:120]!r})")
expect("Qwen" not in res.reply,
       "the parked tier is never named as the primary the user missed out on")

# Re-enabling is genuinely one flag: flip it and the tier returns to the front.
_reenabled = replace(PARKED_PROVIDERS[0], enabled=True)
_restored = tuple(
    p for p in (_reenabled,) + tuple(ALL_PROVIDERS[1:]) if p.enabled
)
expect(_restored[0].name == "qwen",
       "flipping enabled=True puts Qwen back at the head of the chain")
expect([p.name for p in _restored]
       == ["qwen", "groq", "openrouter", "gemini", "ollama"],
       f"...restoring the full documented order (got {[p.name for p in _restored]})")
sess = FakeSession(tmp / "reenabled", text_burned=True)
eng = chain_engine(sess, {"qwen": FakeClient([
    FakeResponse(FakeMessage(content="Qwen is back."))]), }, chain=_restored)
res = eng.run_turn("hello", campaign_id="reenabled")
expect(res.provider == "qwen" and res.provider_fallback is False,
       "a re-enabled Qwen answers as the primary, with no banner")
expect(res.reply == "Qwen is back.", "and its reply is passed through clean")

# --- /health and the startup print tell the same story ---------------------
#
# Asserted against the source rather than by importing server.py: importing it
# pulls in the dashboard router and webui assets, which are owned by another
# workstream. A test of the provider chain should not fail because their files
# are mid-edit.
expect('"provider": PRIMARY_PROVIDER.name' in SERVER_SOURCE,
       "/health reports the ACTIVE primary, which follows the enabled flags")
expect('"parked_providers"' in SERVER_SOURCE,
       "/health lists parked tiers rather than letting them vanish silently")
expect("parked_reason=p.parked_reason" in SERVER_SOURCE,
       "...with the reason attached, so nobody hunts for a key problem")
expect("for p in llm_client.PARKED_PROVIDERS" in SERVER_SOURCE,
       "...derived from the same single source as the chain itself")
expect('"providers": [' in SERVER_SOURCE
       and "for p in PROVIDER_CHAIN" in SERVER_SOURCE,
       "/health's `providers` lists only tiers that will actually be tried")
expect("PARKED, will not be tried" in SERVER_SOURCE,
       "the startup print announces parked tiers instead of hiding them")
expect("llm_client.parked_summary(p)" in SERVER_SOURCE,
       "...using the shared summariser, not its own truncation")
# A naive .split(".") cut the reason in half at the dot inside
# "AllocationQuota.FreeTierOnly", printing a sentence that stopped mid-word.
_summary = llm_client.parked_summary(PARKED_PROVIDERS[0])
expect(not _summary.endswith("AllocationQuota."),
       f"the one-line summary does not split inside an error code (got ...{_summary[-40:]!r})")
expect(0 < len(_summary) <= 155, f"the summary is one short line (len {len(_summary)})")
expect("\n" not in _summary, "the summary really is one line")
expect(llm_client.parked_summary(PRIMARY_PROVIDER) == "",
       "an active tier summarises to nothing -- there is nothing to explain")
expect("primary (answers first)" in SERVER_SOURCE,
       "the startup print names which tier answers first")
expect(all(p.parked_reason for p in PARKED_PROVIDERS),
       "every parked tier carries a reason -- an unexplained one is a bug report")
expect("parked_reason" not in json.dumps(PRIMARY_PROVIDER.to_dict()),
       "an active tier carries no parked_reason to confuse the dashboard")


# ==========================================================================
print("\n=== a fallover NEVER replays a mutating tool call ===")
# ==========================================================================
#
# The highest-risk part of the change. Tier 1 asks for a real edit, the edit
# runs and renders, and only THEN does tier 1 run out of quota. Tier 2 must
# pick up the accumulated messages, not re-run the edit.


class QuotaAfterOneCall(FakeClient):
    """Answers with a mutating tool call once, then 429s forever."""

    def create(self, **kwargs):
        self.requests.append(kwargs)
        if len(self.requests) == 1:
            return FakeResponse(FakeMessage(tool_calls=[
                FakeToolCall("c1", "recut",
                             json.dumps({"clip_id": "candidate_01", "start": 2.0}))]))
        raise Boom("quota exhausted mid-turn", status_code=429)


sess = FakeSession(tmp / "noreplay", text_burned=False)
t1 = QuotaAfterOneCall([])
t2 = FakeClient([FakeResponse(FakeMessage(content="Picking up where that left off."))])
eng = chain_engine(sess, {"qwen": t1, "groq": t2})
res = eng.run_turn("recut candidate_01", campaign_id="noreplay")

recuts = [c for c in sess.calls if c[0] == "recut"]
expect(len(recuts) == 1, f"the mutating tool ran EXACTLY once across the fallover (got {len(recuts)})")
expect(len([t for t in res.tool_calls if t.name == "recut"]) == 1,
       "the turn reports one recut, not two")
expect(len([c for c in sess.calls if c[0] == "check_requirement_compliance"]) == 1,
       "its compliance check also ran exactly once")
expect(len(res.compliance) == 1, "one edit -> one compliance entry, not a duplicate")
expect(res.clips_changed == ["candidate_01"], "the clip is listed once")

# The second tier received the ALREADY-EXECUTED call and its result, so it has
# no reason to ask for it again -- the conversation was carried forward whole.
carried = t2.requests[0]["messages"]
expect([m["role"] for m in carried] == ["system", "user", "assistant", "tool"],
       f"the accumulated messages were carried forward intact (got {[m['role'] for m in carried]})")
expect(carried[2].get("tool_calls")[0]["id"] == "c1",
       "the assistant tool_call from the exhausted tier is preserved")
expect(json.loads(carried[3]["content"])["compliance_check"]["status"] == "violations",
       "and so is the Python compliance verdict attached to it")
expect(t1.requests[-1]["messages"][-1]["role"] == "tool",
       "the retry the primary refused was the follow-up, not a fresh turn")
expect(res.provider == "groq" and res.provider_fallback is True,
       "mid-turn fallover is still reported as a fallover")
expect("NOT the primary" in res.reply, "and still told to the user in words")

# The guardrail did not go missing across the provider switch.
expect(res.compliance[0].status == "violations",
       "the Python compliance verdict survives a mid-turn provider change")
expect("Required on-screen text" in res.compliance[0].violations,
       "and still names the real violation")


# ==========================================================================
print("\n=== a failed turn still surfaces the edit it already made ===")
# ==========================================================================
#
# The regression: run_turn had try/finally with no except, so an upstream error
# on a LATER round-trip threw the populated ChatTurnResult away. The clip was
# mutated and non-compliant on disk and the caller got a bare 503 mentioning
# neither. Absence must never read as a pass -- including on the error path.

sess = FakeSession(tmp / "partial", text_burned=False)
edit_then_quota = QuotaAfterOneCall([])
edit_then_quota.script = []
eng = chain_engine(sess, {"qwen": edit_then_quota, "groq": QuotaClient([]),
                          "openrouter": QuotaClient([]), "gemini": QuotaClient([]),
                          "ollama": QuotaClient([])})
try:
    eng.run_turn("turn the captions off on candidate_01", campaign_id="partial")
    expect(False, "the exhausted chain still raises")
except ProviderChainExhausted as exc:
    expect(exc.partial is not None,
           "the partial turn rides out on the exception instead of being discarded")
    p = exc.partial
    expect(p["clips_changed"] == ["candidate_01"],
           f"the mutated clip is named in the error body (got {p['clips_changed']})")
    expect(len(p["compliance"]) == 1, "the compliance array survives the failure")
    expect(p["compliance"][0]["status"] == "violations",
           "and it still says the clip VIOLATES the brief")
    expect("Required on-screen text" in p["compliance"][0]["violations"],
           "naming the real REQUIRED element")
    expect(p["compliance"][0]["report"]["compliant"] is False,
           "the verbatim Python report rides along too")
    expect(len(p["tool_calls"]) == 1 and p["tool_calls"][0]["ok"] is True,
           "the executed edit is listed, marked as having succeeded")
    expect(p["provider"] == "qwen", "the partial says which tier got as far as it did")
    # A client that renders only error.message must still learn about it.
    expect("already been rendered to disk" in exc.partial_notice,
           "the plain-text notice says an edit landed")
    expect("VIOLATES REQUIRED brief element" in exc.partial_notice,
           "the plain-text notice names the violation")
    expect("Required on-screen text" in exc.partial_notice,
           "...specifically")
    expect("sk-" not in json.dumps(p) and "gsk_" not in json.dumps(p),
           "no key material in the partial body")
    expect(set(p) == set(ChatTurnResult(campaign_id="x").to_dict()),
           "the partial is a full ChatTurnResult body, not a bespoke shape")

# A turn that failed BEFORE doing anything carries no partial -- no noise.
sess = FakeSession(tmp / "nopartial", text_burned=True)
eng = chain_engine(sess, {"qwen": QuotaClient([]), "groq": QuotaClient([]),
                          "openrouter": QuotaClient([]), "gemini": QuotaClient([]),
                          "ollama": QuotaClient([])})
try:
    eng.run_turn("hello", campaign_id="nopartial")
    expect(False, "the exhausted chain raises")
except ProviderChainExhausted as exc:
    expect(exc.partial is None, "a turn that changed nothing carries no partial")
    expect(exc.partial_notice == "", "and no misleading 'an edit landed' notice")

# An unverifiable check on the error path still says UNKNOWN, never nothing.
sess = FakeSession(tmp / "partial_unver", compliance_ok=False)
eng = chain_engine(sess, {"qwen": QuotaAfterOneCall([]), "groq": QuotaClient([]),
                          "openrouter": QuotaClient([]), "gemini": QuotaClient([]),
                          "ollama": QuotaClient([])})
try:
    eng.run_turn("recut candidate_01", campaign_id="partial_unver")
    expect(False, "raises")
except ProviderChainExhausted as exc:
    expect(exc.partial["compliance"][0]["status"] == "unverified",
           "an unverifiable clip is 'unverified' in the error body, not omitted")
    expect("could NOT be verified" in exc.partial_notice,
           "the notice says compliance is unknown rather than staying silent")
    expect("not as a pass" in exc.partial_notice, "and spells out that unknown is not a pass")

expect(llm_client.incomplete_turn_notice(ChatTurnResult(campaign_id="x")) == "",
       "the notice builder says nothing when nothing happened")


# ==========================================================================
print("\n=== redaction is unconditional, not a transport-layer favour ===")
# ==========================================================================
#
# The gap this closes: the sweep used to live only in server.py, so the CLI, a
# test, or a dashboard that imports rather than going over HTTP got no sweep at
# all and fell back on every append site remembering to redact.


class LeakyQuotaClient(FakeClient):
    """429s with a body echoing a key, for whichever tier is asked."""

    def __init__(self, leaked):
        super().__init__([])
        self.leaked = leaked

    def create(self, **kwargs):
        self.requests.append(kwargs)
        raise Boom('{"error":{"message":"limit hit for key ' + self.leaked + '"}}',
                   status_code=429)


for tier_name, fake_key in FAKE_KEYS.items():
    sess = FakeSession(tmp / f"sweep_{tier_name}", text_burned=True)
    # Tier 1 leaks the key in a quota body; tier 2 answers, and the leak has to
    # be gone from the object handed back -- with no HTTP layer involved.
    eng = chain_engine(sess, {
        "qwen": LeakyQuotaClient(fake_key),
        "groq": FakeClient([FakeResponse(FakeMessage(content="ok"))]),
    })
    res = eng.run_turn("hello", campaign_id="sweep")
    expect(fake_key not in json.dumps(res.to_dict()),
           f"{tier_name} key shape is swept from a DIRECT run_turn result (no HTTP)")
    expect(all(fake_key not in w for w in res.warnings),
           f"{tier_name}: warnings[] are clean when read as attributes, not just via to_dict()")
    expect(all(fake_key not in a.detail for a in res.provider_chain),
           f"{tier_name}: provider_chain[].detail is clean as an attribute too")

# The guarantee holds for run_chat_turn, the public entry point the CLI uses.
camp = tmp / "sweep_campaigns"
(camp / "acme").mkdir(parents=True)
_real_open_session = llm_client.open_session
llm_client.open_session = lambda d: FakeSession(tmp / "sweep_entry", text_burned=True)
try:
    res = llm_client.run_chat_turn(
        "acme", "hello", campaigns_dir=camp,
        client=LeakyQuotaClient(FAKE_KEYS["ollama"]),
    )
    expect(False, "the single injected client cannot fall over, so this raises")
except ProviderChainExhausted as exc:
    expect(FAKE_KEYS["ollama"] not in str(exc),
           "run_chat_turn's error path is swept for an opaque-token key too")
finally:
    llm_client.open_session = _real_open_session

expect("redact_in_place" in LLM_SOURCE and "return result.redact_in_place()" in LLM_SOURCE,
       "the sweep is applied where the result LEAVES the chat loop")
expect(SERVER_SOURCE.count("redact_payload") >= 1,
       "server.py keeps a belt-and-braces sweep (now redundant, not load-bearing)")

# The env-line shape the reviewer flagged: `\b` cannot fire after `_`.
expect("[redacted]" in redact("OLLAMA" + "_API_KEY=" + "abcdef123456"),
       "a <PROVIDER>_API_KEY=<token> env line is redacted (the `\\b`-after-underscore gap)")
expect("[redacted]" in redact("SOME" + "_TOKEN=" + "abcdef123456"),
       "...and the same shape with TOKEN")
expect(redact("monkey: business") == "monkey: business",
       "but `monkey:` still does not match -- letters/digits before `key` are excluded")
expect(redact("the turkey ate") == "the turkey ate", "ordinary words are untouched")
# The aggressive opaque sweep must stay OUT of plain redact().
expect("_OPAQUE_TOKEN_RE.sub" not in LLM_SOURCE.split("def redact(")[1].split("def ")[0],
       "redact() itself does not run the opaque-token sweep")


# ==========================================================================
print("\n=== model discovery (defaults are defaults, not the last word) ===")
# ==========================================================================


class FakeModels:
    def __init__(self, ids_or_entries, raises=None):
        self._entries = [
            {"id": e} if isinstance(e, str) else e for e in ids_or_entries
        ]
        self._raises = raises

    def list(self):
        if self._raises:
            raise self._raises
        return type("Listing", (), {"data": self._entries})()


class CatalogueClient(FakeClient):
    def __init__(self, script, ids_or_entries, raises=None):
        super().__init__(script)
        self.models = FakeModels(ids_or_entries, raises)


qwen_cfg, groq_cfg, or_cfg, gem_cfg, oll_cfg = ALL_PROVIDERS

# 1. The default wins whenever the provider actually offers it.
r = llm_client.ModelResolver()
got = r.resolve(qwen_cfg, CatalogueClient([], ["qwen-plus", "qwen-max"]))
expect(got.model == QWEN_MODEL and got.source == "default",
       f"a valid default is used untouched (got {got.model!r}/{got.source})")
expect(got.note == "", "and says nothing, because there is nothing to report")

# 2. A stale default is replaced from the live catalogue.
r = llm_client.ModelResolver()
got = r.resolve(gem_cfg, CatalogueClient([], [
    "models/gemini-2.5-flash", "models/gemini-2.5-pro",
    "models/text-embedding-004", "models/imagen-4.0", "models/veo-3.0",
]))
expect(got.source == "discovered", f"a missing default triggers substitution (got {got.source})")
expect("flash" in got.model, f"the tier's preference rules pick a flash model (got {got.model!r})")
expect("embedding" not in got.model and "imagen" not in got.model and "veo" not in got.model,
       "non-chat models are excluded")
expect(GEMINI_MODEL in got.note and got.model in got.note,
       "the substitution is explained, naming both the old and new id")

# 3. OpenRouter: free-only, and the catalogue's own tool-support flag is honoured.
r = llm_client.ModelResolver()
got = r.resolve(or_cfg, CatalogueClient([], [
    {"id": "vendor/paid-model", "supported_parameters": ["tools"]},
    {"id": "vendor/chatty:free", "supported_parameters": ["temperature"]},
    {"id": "vendor/tooly:free", "supported_parameters": ["tools", "tool_choice"]},
]))
expect(got.model == "vendor/tooly:free",
       f"only a :free model that advertises tools is chosen (got {got.model!r})")
expect(llm_client._advertises_tools({"supported_parameters": ["tools"]}) is True,
       "tool support is read from the catalogue when present")
expect(llm_client._advertises_tools({"id": "x"}) is None,
       "a silent catalogue is UNKNOWN, not 'no'")
expect(llm_client.select_model(or_cfg, [{"id": "vendor/quiet:free"}]) == "vendor/quiet:free",
       "an id with no capability metadata stays eligible -- unknown is not a rejection")

# 4. Discovery failure keeps the tier alive, with its own distinct state.
r = llm_client.ModelResolver()
got = r.resolve(groq_cfg, CatalogueClient([], [], raises=Boom("network down", status_code=500)))
expect(got.model == GROQ_MODEL, "a failed catalogue call falls back to the default")
expect(got.source == "default_after_discovery_failed",
       f"...and says so as its own state (got {got.source})")
expect("not exhausted quota" in got.note and "not a bad key" in got.note,
       "the note explicitly distinguishes discovery failure from quota and auth")
expect(got.model == GROQ_MODEL, "the tier is NOT taken down by discovery failing")

# A catalogue with nothing matching also degrades rather than dying.
r = llm_client.ModelResolver()
got = r.resolve(oll_cfg, CatalogueClient([], ["nomic-embed-text", "llama-guard"]))
expect(got.model == OLLAMA_MODEL and got.source == "default_after_discovery_failed",
       "no rule-matching id -> keep the default and flag it")

# 5. Cached per process: one catalogue call per tier, not one per turn.
cat = CatalogueClient([], ["qwen-plus"])
r = llm_client.ModelResolver()
calls = []
_orig_list = cat.models.list
cat.models.list = lambda: (calls.append(1), _orig_list())[1]
r.resolve(qwen_cfg, cat); r.resolve(qwen_cfg, cat); r.resolve(qwen_cfg, cat)
expect(len(calls) == 1, f"discovery is cached per process (got {len(calls)} catalogue calls)")
r.resolve(qwen_cfg, cat, force=True)
expect(len(calls) == 2, "force=True re-reads, for the stale-id retry path")

# 6. A model-not-found at request time re-resolves and retries ONCE.
expect(is_quota_error(Boom(status_code=404, body={
    "error": {"message": "model_not_found"}})) is False,
    "a stale model id is NOT quota -- it must not silently burn a tier")
expect(is_auth_error(Boom(status_code=404, body={
    "error": {"message": "The model `x` does not exist"}})) is False,
    "...and it is not an auth problem either")
expect(llm_client.is_model_not_found(Boom(status_code=404, body={
    "error": {"message": "No endpoints found for vendor/gone:free"}})),
    "'no endpoints found' is recognised as a stale id")
expect(llm_client.is_model_not_found(Boom(status_code=400, code="model_not_found")),
       "a model_not_found code is recognised whatever the status")
expect(not llm_client.is_model_not_found(Boom(status_code=429)),
       "a 429 is not mistaken for a stale model id")
expect(not llm_client.is_model_not_found(Boom(status_code=401)),
       "a 401 is not mistaken for a stale model id")


class StaleThenFine(CatalogueClient):
    def create(self, **kwargs):
        self.requests.append(kwargs)
        if kwargs["model"] == GEMINI_MODEL:
            raise Boom(f'model {kwargs["model"]} does not exist', status_code=404)
        return FakeResponse(FakeMessage(content="answered on the discovered id"))


# The catalogue LISTS the default but serving rejects it -- the mismatch case
# that a catalogue check alone cannot catch, so the retry path is the only
# thing that saves the tier.
stale = StaleThenFine([], [GEMINI_MODEL, "gemini-flash-latest"])
router = ProviderRouter([gem_cfg], {"gemini": stale}, resolver=llm_client.ModelResolver())
resp, cfg = router.complete(messages=[], tools=[])
expect(len(stale.requests) == 2,
       f"a stale id costs exactly one retry, not a storm (got {len(stale.requests)})")
expect(stale.requests[0]["model"] == GEMINI_MODEL, "the default is tried first")
expect(stale.requests[1]["model"] == "gemini-flash-latest",
       "the retry uses a different id from the live catalogue")
expect(resp.choices[0].message.content == "answered on the discovered id",
       "and the turn is saved rather than failing on a stale constant")

# When the catalogue already disagrees with the default, no wasted round-trip.
early = StaleThenFine([], ["gemini-flash-latest"])
router2 = ProviderRouter([gem_cfg], {"gemini": early}, resolver=llm_client.ModelResolver())
router2.complete(messages=[], tools=[])
expect(len(early.requests) == 1,
       f"a default known-absent is substituted BEFORE the first call (got {len(early.requests)})")
expect(any("rejected" in n and "retried once" in n for n in router.model_notes),
       "the substitution is reported, not silent")
expect(router.attempts[-1].model_source == "discovered",
       "the attempt log records that the id was discovered, not defaulted")
expect(router.attempts[-1].model == "gemini-flash-latest",
       "and records which id actually answered")
expect(router2.attempts[-1].model_source == "discovered",
       "the pre-emptive substitution is also logged as discovered")

# Discovery is OFF for injected fake clients, so unit tests never need a catalogue.
sess = FakeSession(tmp / "nodiscover", text_burned=True)
eng = engine_for(sess, [FakeResponse(FakeMessage(content="hi"))])
expect(eng.router.discover_models is False,
       "an injected client disables discovery -- a fake has no catalogue")
expect(eng.run_turn("x").model == CHAT_MODEL, "so the default constant is used as-is")

# The constants are still one-per-provider, now documented as defaults.
expect("defaults, not the final word" in LLM_SOURCE,
       "the module docstring says the constants are defaults, not the last word")
expect("May substitute" in LLM_SOURCE or "may substitute" in LLM_SOURCE,
       "the ProviderConfig field says discovery can override it")


# ==========================================================================
print("\n=== the HTTP body the caller actually receives ===")
# ==========================================================================
#
# fastapi is not installed here, so `clipper.server` cannot be imported and a
# real request cannot be issued. The body construction therefore lives in
# llm_client as `error_body` / `error_body_from` -- no web framework in scope
# -- and is tested DIRECTLY here. server.py's `_error`/`_error_from` are then
# pure transport: status code + JSONResponse. That leaves only the JSON
# encoding untested, not the "did the verdict reach the caller" hop.

sess = FakeSession(tmp / "httpbody", text_burned=False)
eng = chain_engine(sess, {"qwen": QuotaAfterOneCall([]), "groq": QuotaClient([]),
                          "openrouter": QuotaClient([]), "gemini": QuotaClient([]),
                          "ollama": QuotaClient([])})
try:
    eng.run_turn("recut candidate_01", campaign_id="httpbody")
    expect(False, "the chain is exhausted")
except ProviderChainExhausted as exc:
    # Python unbinds `exc` at the end of the except clause, so keep what we
    # need. `_raw_partial` is the pre-sweep body, for comparing against.
    body = llm_client.error_body_from(exc, exc.code, str(exc))
    _raw_partial = exc.partial

expect(set(body) == {"error", "partial"},
       f"`partial` is a SIBLING of `error`, not nested inside it (got {sorted(body)})")
expect(set(body["error"]) == {"code", "message"},
       "`error` still has exactly its two documented keys")
expect(body["error"]["code"] == "provider_chain_exhausted", "the code rides through")
expect(body["error"]["message"].startswith("IMPORTANT:"),
       "error.message really is PREFIXED with the notice, not just appended")
expect("VIOLATES REQUIRED brief element" in body["error"]["message"],
       "a client rendering only error.message still learns the clip broke the brief")
expect("Every provider in the fallback chain" in body["error"]["message"],
       "...and the original error text is still there after the prefix")
expect(body["partial"]["compliance"][0]["status"] == "violations",
       "the structured verdict is in the HTTP body, not only on the exception")
expect(body["partial"]["clips_changed"] == ["candidate_01"],
       "the mutated clip is named in the HTTP body")

# redact_payload must not mangle the report -- the frontend renders it verbatim.
_raw_report = _raw_partial["compliance"][0]["report"]
expect(body["partial"]["compliance"][0]["report"] == _raw_report,
       "the ComplianceReport survives redact_payload byte-for-byte")
expect(body["partial"]["compliance"][0]["report"]["compliant"] is False,
       "...including its booleans, which a naive string sweep would stringify")
_osd = [r for r in body["partial"]["compliance"][0]["report"]["results"]
        if r["element"] == "Required on-screen text"][0]
expect(_osd["status"] == Status.FAIL.value,
       f"...and the tri-state FAIL survives to the HTTP body (got {_osd['status']})")
expect(any(r["status"] == Status.MANUAL.value
           for r in body["partial"]["compliance"][0]["report"]["results"]),
       "MANUAL rows survive too -- the report is renderable, not gutted")
expect(isinstance(json.dumps(body), str), "the whole error body is JSON-serialisable")

# No partial -> no sibling key at all, and no phantom prefix.
_plain = llm_client.error_body("invalid_request", "campaign_id is required.")
expect(set(_plain) == {"error"}, "an error with no partial carries no `partial` key")
expect(_plain["error"]["message"] == "campaign_id is required.", "the message is untouched")
_noattr = llm_client.error_body_from(InvalidRequest("bad id"), "invalid_request", "bad id")
expect(set(_noattr) == {"error"}, "an exception with no partial produces the plain shape")

# Key material is swept on the error path too.
_leaky = llm_client.error_body(
    "upstream_failure", "provider said " + FAKE_KEYS["groq"],
    {"warnings": ["echo " + FAKE_KEYS["google"]],
     "compliance": [{"report": {"compliant": True}}]},
)
expect(all(k not in json.dumps(_leaky) for k in FAKE_KEYS.values()),
       "no key material of any tier's shape survives into the error body")
expect(_leaky["partial"]["compliance"][0]["report"]["compliant"] is True,
       "the sweep still leaves the report's booleans intact")

# server.py must keep delegating, so this logic cannot drift back out of test.
expect("error_body_from(exc, code, message)" in SERVER_SOURCE
       and "error_body(code, message, partial)" in SERVER_SOURCE,
       "server.py delegates body construction to the tested functions")
expect("redact_payload(result.to_dict())" in SERVER_SOURCE,
       "the 200 path is swept too")
expect(SERVER_SOURCE.count("_error_from(exc") == 2,
       "both the ChatError and the generic-500 handlers fold in the partial")


# ==========================================================================
print("\n=== 'did the guardrail run?' is answered by the response itself ===")
# ==========================================================================
#
# An empty compliance[] used to mean two very different things -- "no clip was
# modified" (fine) and "a clip was modified and its verdict went missing"
# (alarm) -- separable only by correlating against tool_calls[].mutating. That
# correlation lived in the dashboard, i.e. in exactly one client; every other
# client read a missing verdict as a pass. These three fields answer it in the
# body, so no client has to infer it.

# 1. A turn with no tools at all: nothing ran, and it reads as nothing ran.
sess = FakeSession(tmp / "ran_none", text_burned=True)
eng = engine_for(sess, [FakeResponse(FakeMessage(content="Just chatting."))])
res = eng.run_turn("hi", campaign_id="ran_none")
body = res.to_dict()
expect(body["compliance"] == [] and body["edits_executed"] == 0,
       "no edit ran, so there is nothing to verify")
expect(body["compliance_ran"] is False,
       "compliance_ran is false when the Python check never ran")
expect(body["compliance_complete"] is True,
       "a turn with no edits is COMPLETE, not suspicious -- 0 verdicts owed")

# 2. A real edit: the check ran, and the turn says so without the client
#    having to look at tool_calls at all.
sess = FakeSession(tmp / "ran_edit", text_burned=False)
eng = engine_for(sess, [
    FakeResponse(FakeMessage(tool_calls=[
        FakeToolCall("c1", "update_captions",
                     json.dumps({"clip_id": "candidate_01", "enabled": False}))])),
    FakeResponse(FakeMessage(content="Captions off.")),
])
res = eng.run_turn("captions off", campaign_id="ran_edit")
body = res.to_dict()
expect(body["edits_executed"] == 1, "the executed edit is counted")
expect(body["compliance_ran"] is True, "compliance_ran is true when a verdict exists")
expect(body["compliance_complete"] is True,
       "one edit, one verdict -> complete")
expect(body["compliance"][0]["status"] == "violations",
       "and the verdict itself is the real Python one")

# 3. The alarm state, constructed directly: an edit executed and its verdict
#    is missing. This is the case that used to be indistinguishable from (1).
_alarm = ChatTurnResult(campaign_id="x")
_alarm.tool_calls.append(ToolCallRecord(
    id="c1", name="recut", ok=True, mutating=True, clip_id="candidate_01"))
_alarm.edits_executed = 1
_body = _alarm.to_dict()
expect(_body["compliance"] == [] and _body["edits_executed"] == 1,
       "fixture: an edit ran and no verdict came back")
expect(_body["compliance_complete"] is False,
       "a missing verdict for an executed edit is FALSE, not silence")
expect(_body["compliance_ran"] is False,
       "...and compliance_ran is false, so the two cases differ in the body")
expect(ChatTurnResult(campaign_id="x").to_dict()["compliance_complete"] is True,
       "while the empty turn stays complete -- the two are now distinguishable")

# 4. An edit REJECTED before dispatch never touched a clip, so it must not be
#    counted as owing a verdict. Counting it would manufacture a false alarm on
#    every malformed tool call the model emits.
sess = FakeSession(tmp / "ran_badargs", text_burned=True)
eng = engine_for(sess, [
    FakeResponse(FakeMessage(tool_calls=[
        FakeToolCall("c1", "recut", "{not json")])),
    FakeResponse(FakeMessage(content="Sorry, retrying.")),
])
res = eng.run_turn("recut it", campaign_id="ran_badargs")
body = res.to_dict()
expect(body["tool_calls"][0]["mutating"] is True,
       "fixture: the call was for a mutating tool")
expect(sess.calls == [], "fixture: the handler never actually ran")
expect(body["edits_executed"] == 0,
       "a call rejected before dispatch is not an executed edit")
expect(body["compliance_complete"] is True,
       "...so it does not raise a false alarm about a missing verdict")

# 5. The fields are DERIVED, not stored: they cannot drift from the arrays
#    they describe, however a future edit assembles the result.
_derived = ChatTurnResult(campaign_id="x")
expect(_derived.compliance_ran is False, "derived: no compliance -> false")
_derived.compliance.append(ComplianceEntry.unverified("c", "recut", "probe failed"))
expect(_derived.compliance_ran is True,
       "derived: appending a verdict flips compliance_ran with no bookkeeping call")
expect("compliance_ran" not in {f.name for f in dc_fields(ChatTurnResult)}
       and "compliance_complete" not in {f.name for f in dc_fields(ChatTurnResult)},
       "neither flag is a stored field that could be set inconsistently")

# 6. An `unverified` verdict still counts as the guardrail having run: it is
#    the honest "unknown", and it must not read as "nothing happened".
sess = FakeSession(tmp / "ran_unverified", compliance_ok=False)
eng = engine_for(sess, [
    FakeResponse(FakeMessage(tool_calls=[
        FakeToolCall("c1", "recut",
                     json.dumps({"clip_id": "candidate_01", "start": 1.0}))])),
    FakeResponse(FakeMessage(content="Recut.")),
])
res = eng.run_turn("recut", campaign_id="ran_unverified")
body = res.to_dict()
expect(body["compliance"][0]["status"] == "unverified", "fixture: the check failed")
expect(body["compliance_ran"] is True and body["compliance_complete"] is True,
       "an unverified verdict is still a verdict -- the edit is accounted for")
expect(body["edits_executed"] == 1, "and the edit is still counted")


# ==========================================================================
print("\n=== report and status cannot disagree ===")
# ==========================================================================
#
# A badge ("VIOLATES the brief") and its detail block are rendered separately.
# If a verdict could carry no report, the badge would sit above an empty box --
# or, the other way round, an "UNVERIFIED - not a pass" badge above a full
# green report. Neither is now constructible.

for _status in ("clean", "violations"):
    try:
        ComplianceEntry(clip_id="c", status=_status, report=None)
        expect(False, f"a {_status!r} entry with report=None is rejected")
    except ValueError as exc:
        expect("requires a report" in str(exc),
               f"a {_status!r} verdict CANNOT be built without its report")

try:
    ComplianceEntry(clip_id="c", status="unverified",
                    report={"compliant": True, "results": []})
    expect(False, "an unverified entry carrying a report is rejected")
except ValueError as exc:
    expect("cannot carry a report" in str(exc),
           "the coupling holds in BOTH directions, so a badge cannot outrank "
           "its own evidence")

expect(ComplianceEntry(clip_id="c", status="clean",
                       report={"compliant": True, "results": []}).report is not None,
       "the legal combinations still construct normally")
expect(ComplianceEntry.unverified("c", "recut", "why").report is None,
       "the unverified factory produces the legal shape")

# The invariant holds on every entry the ENGINE emits, not just hand-built ones.
for _fixture, _kw in (
    ("coupled_clean", {"text_burned": True}),
    ("coupled_violations", {"text_burned": False}),
    ("coupled_unverified", {"compliance_ok": False}),
    ("coupled_raises", {"compliance_raises": True}),
):
    _s = FakeSession(tmp / _fixture, **_kw)
    _e = engine_for(_s, [
        FakeResponse(FakeMessage(tool_calls=[
            FakeToolCall("c1", "update_audio",
                         json.dumps({"clip_id": "candidate_01"}))])),
        FakeResponse(FakeMessage(content="Done.")),
    ])
    _entries = _e.run_turn("swap the audio", campaign_id=_fixture).to_dict()["compliance"]
    expect(bool(_entries), f"{_fixture}: an entry was emitted at all")
    for _entry in _entries:
        _has = _entry["report"] is not None
        expect(_has == (_entry["status"] != "unverified"),
               f"{_fixture}: status {_entry['status']!r} and report presence agree")

# A tool that returns ok=True with NO report is a real possibility -- ToolResult
# .compliance is Optional -- and it must degrade to unverified, not raise inside
# the guardrail and not be dressed up as a pass.
class NoReportSession(FakeSession):
    def check_requirement_compliance(self, **kwargs):
        self.calls.append(("check_requirement_compliance", kwargs))
        return ToolResult(ok=True, tool="check_requirement_compliance",
                          message="looks fine to me", clip_id="candidate_01",
                          compliance=None, violations=[])


sess = NoReportSession(tmp / "noreport")
eng = engine_for(sess, [
    FakeResponse(FakeMessage(tool_calls=[
        FakeToolCall("c1", "recut",
                     json.dumps({"clip_id": "candidate_01", "start": 1.0}))])),
    FakeResponse(FakeMessage(content="Recut.")),
])
res = eng.run_turn("recut", campaign_id="noreport")
_entry = res.to_dict()["compliance"][0]
expect(_entry["status"] == "unverified",
       f"an ok result with no report becomes UNVERIFIED (got {_entry['status']!r})")
expect(_entry["report"] is None and _entry["error"],
       "...carrying the reason instead of an empty verdict")
expect("not as a pass" in _entry["error"],
       "...and saying in words that it is not a pass")


# ==========================================================================
print("\n=== a partial says so about itself ===")
# ==========================================================================
#
# A partial is deliberately shape-identical to a 200 so one renderer handles
# both. That is also the risk: detached from the error that carried it --
# cached, logged, replayed -- nothing in it said the turn had failed.

sess = FakeSession(tmp / "marker", text_burned=False)
eng = chain_engine(sess, {"qwen": QuotaAfterOneCall([]), "groq": QuotaClient([]),
                          "openrouter": QuotaClient([]), "gemini": QuotaClient([]),
                          "ollama": QuotaClient([])})
try:
    eng.run_turn("recut candidate_01", campaign_id="marker")
    expect(False, "the chain is exhausted")
except ProviderChainExhausted as exc:
    body = llm_client.error_body_from(exc, exc.code, str(exc))

expect(body["partial"]["partial"] is True,
       "the attached partial carries its own `partial: true` marker")
expect(body["partial"]["compliance"][0]["status"] == "violations",
       "...and still carries the real verdict, unchanged by the marker")

_ok_body = ChatTurnResult(campaign_id="x").to_dict()
expect(_ok_body["partial"] is False,
       "a complete turn says `partial: false` rather than omitting the key")
expect("partial" in _ok_body,
       "the marker is ALWAYS present, so it can never be ambiguously absent")
expect(llm_client.mark_partial({"reply": "x"})["partial"] is True,
       "mark_partial stamps an arbitrary turn body")
_source_body = {"reply": "x", "partial": False}
expect(llm_client.mark_partial(_source_body)["partial"] is True
       and _source_body["partial"] is False,
       "mark_partial copies rather than mutating the caller's dict")


# ==========================================================================
print("\n=== reset_chat_history clears the CHAT, never the speech transcript ===")
# ==========================================================================

_hist_dir = tmp / "resetname"
_hist_dir.mkdir(parents=True, exist_ok=True)
_store = ChatHistoryStore(_hist_dir / "chat_history.json",
                          [{"role": "user", "content": "old"}])
_store.clear()
expect(_store.messages == [], "clear() empties the conversation")
expect("speech transcript" in (ChatHistoryStore.clear.__doc__ or ""),
       "clear()'s docstring says plainly what it does NOT touch")

import inspect as _inspect
_sig = _inspect.signature(llm_client.run_chat_turn)
expect("reset_chat_history" in _sig.parameters,
       "run_chat_turn takes the unambiguous name")
expect("reset" in _sig.parameters,
       "the old name is still ACCEPTED as a deprecated alias, so no caller breaks")
expect(_sig.parameters["reset"].default is None,
       "the alias defaults to None so 'not passed' is distinguishable from False")
_doc = llm_client.run_chat_turn.__doc__ or ""
expect("chat_history.json" in _doc and "speech transcript" in _doc,
       "the docstring names the file it clears and the one it does not")

# The alias really is an alias, and a conflict is refused rather than guessed.
try:
    llm_client.run_chat_turn("nope", "hi", campaigns_dir=tmp,
                             reset_chat_history=True, reset=False)
    expect(False, "conflicting reset flags are rejected")
except InvalidRequest as exc:
    expect("deprecated alias" in str(exc),
           "conflicting reset/reset_chat_history is a 422, not a silent guess")
except (CampaignNotFound, Exception) as exc:  # noqa: BLE001
    expect(isinstance(exc, InvalidRequest),
           f"the conflict is caught BEFORE the campaign is resolved (got {type(exc).__name__})")

# The word "transcript" must not come back as a description of chat history.
_reset_doc = SERVER_SOURCE.split("Request body (JSON)")[1].split("Success response")[0]
expect("reset_chat_history" in _reset_doc,
       "server.py's frozen-contract block documents the new field name")
expect("faster-whisper" in _reset_doc,
       "...and explicitly disclaims the speech transcript")
expect("reset_chat_history=reset_chat_history" in SERVER_SOURCE,
       "the endpoint passes the renamed field through")
expect("DEPRECATED REQUEST FIELD" in SERVER_SOURCE,
       "a turn that used the old name is told so in warnings[]")


# ==========================================================================
print("\n=== a new provider outcome cannot ship without an explanation ===")
# ==========================================================================
#
# The failure mode being prevented: someone adds a sixth outcome and it renders
# through `.get(outcome, outcome)` as a bare token, or worse inherits a
# neighbour's sentence. The source-scanning check below sees only the call
# sites it recognises; the constructor check sees all of them.

expect(llm_client.PROVIDER_OUTCOMES
       == set(llm_client.OUTCOME_REASONS) | {"answered"},
       "the closed outcome set is DERIVED from OUTCOME_REASONS, not retyped")
try:
    llm_client.ProviderAttempt(provider="p", label="P", model="m",
                               outcome="mysteriously_sad")
    expect(False, "an unexplained outcome is rejected at construction")
except ValueError as exc:
    expect("is not one of" in str(exc),
           "an outcome with no reason string CANNOT reach a response body")
    expect("app.js" in str(exc),
           "...and the error names the other place that needs updating")
for _known in llm_client.PROVIDER_OUTCOMES:
    expect(llm_client.ProviderAttempt(provider="p", label="P", model="m",
                                      outcome=_known).outcome == _known,
           f"the known outcome {_known!r} still constructs")


# ==========================================================================
print("\n=== retry notes and discovery notes cannot be confused ===")
# ==========================================================================
#
# A live 503 was once reported to the user as a "MODEL DISCOVERY:" event
# because the retry note was appended to model_notes. The test that caught it
# asserted `model_notes == []` in a scenario with no discovery at all, which
# only re-proves the one instance. This exercises BOTH kinds of note in ONE
# turn, so contamination in either direction fails.

RETRY_VOCAB = ("retrying in", "transient server error", "attempt 1 of")
DISCOVERY_VOCAB = ("live catalogue", "could not list", "does not offer",
                   "rejected", "keeping the default")


def note_categories_are_clean(router, where):
    """No note may use the other category's vocabulary. Direction-agnostic."""
    for note in router.model_notes:
        for word in RETRY_VOCAB:
            expect(word not in note,
                   f"{where}: a model-discovery note does not talk about "
                   f"retries ({word!r})")
    for note in router.retry_notes:
        for word in DISCOVERY_VOCAB:
            expect(word not in note,
                   f"{where}: a retry note does not talk about model "
                   f"discovery ({word!r})")


class CatalogueClient(FakeClient):
    """A client with a live /models catalogue that omits the tier's default."""

    def __init__(self, script, ids, flaky_first=False):
        super().__init__(script)
        self.models = self
        self._ids = list(ids)
        self._flaky_first = flaky_first
        self._served = 0

    def list(self):
        return [{"id": i} for i in self._ids]

    def create(self, **kwargs):
        self.requests.append(kwargs)
        if self._flaky_first and self._served == 0:
            self._served += 1
            raise Boom("upstream is overloaded, try again", status_code=503)
        self._served += 1
        return super().create(**kwargs)


# Both events in one turn: the default id is absent from the catalogue (a
# DISCOVERY event) and the first request 503s (a RETRY event).
sess = FakeSession(tmp / "notecat", text_burned=True)
clock = FakeClock()
_groq = ALL_PROVIDERS[1]
_cat = CatalogueClient(
    [FakeResponse(FakeMessage(content="Answered on the retry."))],
    ids=["llama-3.1-8b-instant", "openai/gpt-oss-20b"],
    flaky_first=True,
)
_hist = ChatHistoryStore(sess.output_dir / "chat_history.json")
llm_client.MODEL_RESOLVER.forget(_groq)
eng = ChatEngine(sess, _hist, clients={"groq": _cat}, chain=[_groq],
                 discover_models=True, sleep=clock)
res = eng.run_turn("hello", campaign_id="notecat")

expect(eng.router.model_notes and eng.router.retry_notes,
       f"fixture produced BOTH kinds of note "
       f"(discovery={len(eng.router.model_notes)}, retry={len(eng.router.retry_notes)})")
note_categories_are_clean(eng.router, "both-events turn")
_disc = [w for w in res.warnings if w.startswith("MODEL DISCOVERY:")]
_retr = [w for w in res.warnings if w.startswith("PROVIDER RETRY:")]
expect(len(_disc) == 1 and len(_retr) == 1,
       f"each event is surfaced exactly once under its own label "
       f"(discovery={len(_disc)}, retry={len(_retr)})")
expect(all("retrying in" not in w for w in _disc),
       "the MODEL DISCOVERY warning is not describing a retry")
expect(all("catalogue" not in w for w in _retr),
       "the PROVIDER RETRY warning is not describing model discovery")
expect(res.model != _groq.model,
       f"fixture: discovery really did substitute a model (got {res.model!r})")
llm_client.MODEL_RESOLVER.forget(_groq)

# Every warning prefix in use is one the contract knows about: a THIRD note
# category added without a label of its own would land here.
_prefixes = {w.split(":")[0] for w in res.warnings if w.split(":")[0].isupper()}
expect(_prefixes <= {"MODEL DISCOVERY", "PROVIDER RETRY", "PROVIDER MISCONFIGURED",
                     "PROVIDER UNAVAILABLE", "DEPRECATED REQUEST FIELD",
                     "COMPLIANCE", "IMPORTANT", "NOTE", "GUARDRAIL"},
       f"every uppercase warning label is a known category (got {sorted(_prefixes)})")

# And the two lists are populated from two different places in the source, so
# a future edit cannot quietly merge them back into one.
expect(LLM_SOURCE.count("self.retry_notes.append") == 1
       and "retrying in" in LLM_SOURCE,
       "there is exactly one place a retry note is written")
expect("retrying in" not in LLM_SOURCE.split("self.model_notes.append")[1][:400],
       "and it is not the place model-discovery notes are written")


# ==========================================================================
print("\n=== annotating an error must never mask the error ===")
# ==========================================================================


def failing_turn_engine(session):
    return chain_engine(session, {
        "qwen": QuotaAfterOneCall([]), "groq": QuotaClient([]),
        "openrouter": QuotaClient([]), "gemini": QuotaClient([]),
        "ollama": QuotaClient([])})


# 1. Provider attribution blows up while reporting the error.
sess = FakeSession(tmp / "annot1", text_burned=False)
eng = failing_turn_engine(sess)


def _boom_attribution(_result):
    raise RuntimeError("attribution exploded")


eng._record_provider = _boom_attribution
try:
    eng.run_turn("recut candidate_01", campaign_id="annot1")
    expect(False, "raises")
except ProviderChainExhausted as exc:
    expect(True, "the ORIGINAL fault surfaces, not the annotation's RuntimeError")
    expect(exc.partial is not None,
           "a failure in attribution does not cost us the compliance verdict")
    expect(exc.partial["compliance"][0]["status"] == "violations",
           "the verdict is still the real one")
    expect("attribution failed" in exc.partial_notice,
           "the annotation failure is stated, not swallowed silently")
except RuntimeError:
    expect(False, "the annotation error masked the real fault")

# 2. Assembling the partial itself blows up.
sess = FakeSession(tmp / "annot2", text_burned=False)
eng = failing_turn_engine(sess)
_real_notice = llm_client.incomplete_turn_notice
llm_client.incomplete_turn_notice = lambda r: (_ for _ in ()).throw(
    ValueError("notice exploded"))
try:
    eng.run_turn("recut candidate_01", campaign_id="annot2")
    expect(False, "raises")
except ProviderChainExhausted as exc:
    expect(True, "the ORIGINAL fault still surfaces when partial assembly fails")
    expect(exc.partial is None, "no half-built partial is handed out")
    expect("could not be assembled" in exc.partial_notice,
           "the caller is told the turn touched a clip even though details were lost")
    expect("chat_history.json" in exc.partial_notice,
           "...and where to look for them")
except ValueError:
    expect(False, "the annotation error masked the real fault")
finally:
    llm_client.incomplete_turn_notice = _real_notice

# 3. An exception that refuses attribute assignment (a __slots__-style type).
class UnannotatableError(Exception):
    """Stands in for any exception with no __dict__ to attach to."""

    def __setattr__(self, name, value):
        raise AttributeError(f"cannot set {name!r} on {type(self).__name__}")


class SlotsRaisingSession(FakeSession):
    def recut(self, **kwargs):
        raise UnannotatableError("the real fault")


sess = SlotsRaisingSession(tmp / "annot3", text_burned=False)
eng = engine_for(sess, [
    FakeResponse(FakeMessage(tool_calls=[
        FakeToolCall("c1", "recut", json.dumps({"clip_id": "candidate_01"})),
    ])),
])
try:
    eng.run_turn("recut it", campaign_id="annot3")
    expect(False, "raises")
except UnannotatableError as exc:
    expect("the real fault" in str(exc),
           "an exception that cannot be annotated propagates AS ITSELF")
    expect(getattr(exc, "partial", None) is None,
           "no annotation was attached, and no AttributeError replaced the fault")
except AttributeError:
    expect(False, "attaching the partial masked the real fault with AttributeError")

# 4. The plain-text notice covers the ok=False-but-clip-may-have-changed case.
_r = ChatTurnResult(campaign_id="x")
_r.tool_calls.append(ToolCallRecord(
    id="c1", name="update_captions", ok=False, mutating=True, clip_id="candidate_01"))
_r.compliance.append(ComplianceEntry(
    clip_id="candidate_01", status="clean", after_tool="update_captions",
    # A clean/violations entry cannot be built without its report -- see the
    # report/status coupling section below.
    report={"clip": "candidate_01.mp4", "compliant": True, "summary": "ok",
            "results": []}))
_r.compliance[0].after_tool_ok = False
_notice2 = llm_client.incomplete_turn_notice(_r)
expect("reported FAILURE" in _notice2,
       "a failed edit is called out in error.message, not only in after_tool_ok")
expect("may have changed anyway" in _notice2,
       "...and the message says the clip may have changed regardless")
expect("candidate_01" in _notice2, "...naming the clip")
expect("after_tool_ok=false" in _notice2, "...and pointing at the structured field")


# ==========================================================================
print("\n=== router unit behaviour ===")
# ==========================================================================

two = ALL_PROVIDERS[:2]
r = ProviderRouter(two, {"qwen": QuotaClient([]),
                         "groq": FakeClient([FakeResponse(FakeMessage(content="a")),
                                             FakeResponse(FakeMessage(content="b"))])})
_, cfg = r.complete(messages=[], tools=[])
expect(cfg.name == "groq", "the router returns the tier that answered")
_, cfg2 = r.complete(messages=[], tools=[])
expect(cfg2.name == "groq", "the router stays on the working tier for the rest of the turn")
expect(len(r._clients["qwen"].requests) == 1,
       "an exhausted tier is not re-probed on every round-trip")

# A tier that rejects parallel_tool_calls degrades instead of failing the turn.
class FussyClient(FakeClient):
    def create(self, **kwargs):
        self.requests.append(kwargs)
        if "parallel_tool_calls" in kwargs:
            raise Boom("Unrecognized request argument: parallel_tool_calls",
                       status_code=400)
        return FakeResponse(FakeMessage(content="fine now"))


fussy = FussyClient([])
r = ProviderRouter(ALL_PROVIDERS[:1], {"qwen": fussy})
_, cfg = r.complete(messages=[], tools=[], parallel_tool_calls=False)
expect(cfg.name == "qwen", "a provider that rejects an optional param still answers")
expect("parallel_tool_calls" not in fussy.requests[-1],
       "the unsupported param is dropped on the retry")
_, _ = r.complete(messages=[], tools=[], parallel_tool_calls=False)
expect(len(fussy.requests) == 3,
       f"the rejection is remembered, not re-paid every call (got {len(fussy.requests)})")


# ==========================================================================
print("\n=== secret hygiene ===")
# ==========================================================================

expect(
    "os.environ[config.env_var]" in LLM_SOURCE,
    "the key goes straight from the environment into the client",
)
# A literal key would look like a prefix followed by real key characters. The
# redaction *pattern* (`sk-[A-Za-z0-9...`) must not trip this.
expect(
    re.search(r"sk-[A-Za-z0-9]{6,}", LLM_SOURCE) is None,
    "no literal key-shaped string in llm_client.py",
)
for pattern in (
    "DASHSCOPE_API_KEY=", "GROQ_API_KEY=", "OPENROUTER_API_KEY=",
    "GOOGLE_API_KEY=", "OLLAMA_API_KEY=", "api_key=\"", "api_key='",
):
    expect(pattern not in LLM_SOURCE, f"no literal {pattern!r} in llm_client.py")
expect(
    LLM_SOURCE.count("os.environ") <= 3,
    "the environment is touched in as few places as possible",
)

expect(redact("token sk-abc123def456 here") == "token [redacted] here", "sk- keys are redacted")
expect("[redacted]" in redact("Authorization: Bearer abcdef123456"), "bearer tokens are redacted")
expect("[redacted]" in redact('{"api_key": "zzzzzzzzzzzz"}'), "api_key fields are redacted")
expect(redact("nothing secret here") == "nothing secret here", "ordinary text is untouched")

# The bug this catches: the original patterns only knew `sk-`, so THREE of the
# five tiers' key formats passed through verbatim.
for tier, fake in FAKE_KEYS.items():
    for template in (
        "provider said: {k}",
        'Authorization: Bearer {k}',
        '{{"error":{{"message":"Invalid API Key: {k}"}}}}',
        "https://example.invalid/v1/chat?key={k}",
        "{{'key': '{k}'}}",
    ):
        text = template.format(k=fake)
        expect(fake not in llm_client.redact_provider_text(text),
               f"{tier} key shape is redacted out of provider text: {template[:28]!r}")

# `redact()` alone must cover the four tiers that HAVE a pinnable prefix.
for tier in ("dashscope", "openrouter", "groq", "google"):
    expect(FAKE_KEYS[tier] not in redact(f"leaked {FAKE_KEYS[tier]} here"),
           f"{tier} key shape is caught by redact() itself, not only by truncation")
expect("[redacted]" in redact("gsk_" + "AbCdEf0123456789GhIjKl0123456789MnOpQr012345"),
       "Groq's gsk_ prefix (underscore, not hyphen) is matched")
expect("[redacted]" in redact("AIza" + "SyA0b1C2d3E4f5G6h7I8j9K0l1M2n3O4p5Q6"),
       "Google's AIza prefix is matched")
expect("[redacted]" in redact("?key=" + "AIzaSyA0b1C2d3E4f5G6h7I8j9K0l1M2n3O4p5Q6"),
       "a bare `key=` with no `api` prefix is matched (Google's query-param auth)")
expect("[redacted]" in redact("{'key': 'zzzzzzzzzzzzzzzz'}"),
       "a bare `key:` assignment is matched")
expect("[redacted]" in redact("token = abcdef123456789"), "a `token =` assignment is matched")

# Groq's real 401 body carries no secret -- it must pass through readably, so
# the user can act on it, and still not be a leak.
_groq401 = '{"error":{"message":"Invalid API Key","type":"invalid_request_error"}}'
expect("Invalid API Key" in llm_client.redact_provider_text(_groq401),
       "a body with no key material stays readable -- redaction is not censorship")

# The opaque-token sweep is deliberately NOT in plain redact(), because it
# would eat long campaign ids in 404 messages.
_long_campaign = "acme2024launchcampaignvideo01"
expect(redact(f"No campaign folder named {_long_campaign!r}.").count(_long_campaign) == 1,
       "redact() leaves a long campaign id alone -- the aggressive sweep is provider-only")

# Untrusted upstream text is bounded, hardest for the tier we cannot pattern-match.
_ollama = [p for p in PROVIDER_CHAIN if p.name == "ollama"][0]
expect(_ollama.opaque_key is True, "Ollama Cloud is flagged as having an unpinnable key format")
expect(all(p.opaque_key is False for p in PROVIDER_CHAIN if p.name != "ollama"),
       "the other four tiers have a prefix we can pin")
_long = "x9y8z7 " * 200
expect(len(llm_client.redact_provider_text(_long, _ollama))
       <= llm_client.OPAQUE_KEY_DETAIL_MAX_CHARS + 20,
       "an opaque-key tier's error text is truncated hard, not merely pattern-matched")
expect(len(llm_client.redact_provider_text(_long, ALL_PROVIDERS[0]))
       <= llm_client.PROVIDER_DETAIL_MAX_CHARS + 20,
       "every tier's error text is length-capped")
expect("truncated" in llm_client.redact_provider_text(_long, _ollama),
       "truncation is visible, not silent")

# The recursive sweep protects the 200 path, where provider text also lands.
_swept = llm_client.redact_payload({
    "warnings": ["provider said: " + FAKE_KEYS["groq"]],
    "provider_chain": [{"detail": "bad key " + FAKE_KEYS["dashscope"]}],
    "truncated": False,
    "usage": {"requests": 1},
})
expect(FAKE_KEYS["groq"] not in json.dumps(_swept)
       and FAKE_KEYS["dashscope"] not in json.dumps(_swept),
       "redact_payload sweeps nested strings on the success path too")
expect(_swept["truncated"] is False and _swept["usage"]["requests"] == 1,
       "redact_payload leaves non-strings alone")

# The missing-key error names every variable and the file, and nothing else.
with no_provider_keys():
    expect(api_key_configured() is False, "api_key_configured() reports absence as a bool")
    expect(configured_providers() == [], "no tier reports itself configured")
    try:
        require_api_key(project_root=tmp)
        expect(False, "a missing key raises")
    except LLMNotConfigured as exc:
        text = str(exc)
        for var in PROVIDER_ENV_VARS:
            expect(var in text, f"the error names {var}")
        expect(".env" in text, "the error names the file")
        expect("gitignored" in text, "the error reassures that .env is already ignored")
        expect("sk-" not in text, "the error contains no key material")
    # A tier with no key is refused before any client is constructed.
    try:
        llm_client.build_provider_client(ALL_PROVIDERS[1], project_root=tmp)
        expect(False, "an unconfigured tier refuses to build a client")
    except LLMNotConfigured as exc:
        expect("GROQ_API_KEY" in str(exc) and "sk-" not in str(exc),
               "the per-tier error names the variable and carries no key material")

_note = llm_client.load_env_file(project_root=tmp)
expect(_note is None or isinstance(_note, str),
       "load_env_file returns a human note or None -- never the key value")
expect(_note is None or re.search(r"sk-[A-Za-z0-9]{6,}", _note) is None,
       "load_env_file's note carries no key material")


# ==========================================================================
print("\n=== scope boundaries ===")
# ==========================================================================

expect("fastapi" not in LLM_SOURCE.lower(),
       "llm_client.py has no web-framework import -- it stays unit-testable")
expect("import requests" not in LLM_SOURCE and "urllib.request" not in LLM_SOURCE,
       "llm_client.py makes no ad-hoc HTTP calls of its own")
for banned in ("auto_post", "autopost", "submit_clip", "upload_clip", "scrape_"):
    expect(banned not in LLM_SOURCE.lower(), f"no {banned!r} anywhere in the chat loop")
    expect(banned not in SERVER_SOURCE.lower(), f"no {banned!r} anywhere in the server")
expect(
    "never post" in LLM_SOURCE.lower() or "posts, submits" in LLM_SOURCE.lower(),
    "the chat loop states the never-post boundary in its own docstring",
)
# The only outbound hosts this module knows about are every tier's base_url --
# parked tiers included, since their config is still here -- plus the Singapore
# DashScope host, which is deliberately kept as a documented alternative for a
# future Singapore-issued key and is NOT called by anything.
urls = set(re.findall(r"https?://[^\s\"'`]+", LLM_SOURCE))
_allowed = {p.base_url for p in ALL_PROVIDERS} | {DASHSCOPE_SINGAPORE_BASE_URL}
expect(
    urls == _allowed,
    f"the chat loop knows exactly the chain's hosts and nothing else "
    f"(unexpected: {sorted(urls - _allowed)})",
)
expect(
    DASHSCOPE_SINGAPORE_BASE_URL not in {p.base_url for p in ALL_PROVIDERS},
    "the Singapore host is documentation only -- no tier is pointed at it",
)
expect('host: str = HOST' in SERVER_SOURCE and 'HOST = "127.0.0.1"' in SERVER_SOURCE,
       "the server binds loopback only -- there is no auth layer in Step 2")


print("\n=== intake brief extraction: pasted text -> a form pre-fill proposal ===")
# Separate from the chat loop entirely -- reuses the SAME ProviderRouter, no
# tools, one JSON-mode completion. Never writes anything; only ever returns
# values the caller merges into the intake form's `values` dict, which the
# existing, unchanged new_campaign_submit validation still runs against.

def _extraction_router(reply_json, provider=ALL_PROVIDERS[1], key="groq"):
    client = FakeClient([FakeResponse(FakeMessage(content=reply_json))])
    router = ProviderRouter([provider], {key: client}, discover_models=False)
    return router, client

_FULL_REPLY = json.dumps({
    "campaign_name": "Acme Launch", "source_platform": "Clipping Culture",
    "target_platforms": "TikTok", "payout": "per 1k views",
    "duration": "15-60 seconds", "aspect_ratio": "9:16",
    "required_audio": "", "on_screen_text": "SHOP NOW at Acme.com",
    "hashtags": "#acme #ad @acmehq",
    "other_required": ["Keep the Acme logo visible", "No competitor products on camera"],
    "tone": "hype", "moment_type": "punchy one-liners", "cta": "link in bio",
    "reference_posts": "", "why_it_worked": "", "editing_patterns": "fast cuts",
    "candidate_count": "3",
})

print("\n-- happy path: full response, primary tier answers --")
_router, _client = _extraction_router(_FULL_REPLY)
_result = llm_client.extract_brief_fields("(pasted brief text)", router=_router)
expect(_result.fields["campaign_name"] == "Acme Launch", "a plain field round-trips")
expect(_result.fields["on_screen_text"] == "SHOP NOW at Acme.com",
       "on-screen text is preserved VERBATIM, no normalisation")
expect(_result.fields["other_required"] ==
       "Keep the Acme logo visible\nNo competitor products on camera",
       f"other_required's JSON array becomes one line per requirement, in "
       f"order ({_result.fields['other_required']!r})")
expect(_result.provider_label == "Groq", "reports which tier actually answered")
expect(_result.provider_fallback is False, "the primary tier answering is not a fallback")
expect(_result.notice == "", "no fallback notice when the primary tier answered")

print("\n-- a tier that rejects response_format gets one retry without it --")
# json_object mode is confirmed on every Groq model (checked against Groq's
# own docs), but was NOT verified across the other three tiers -- this is the
# same optional-param degrade already established for parallel_tool_calls,
# generalised, and it is inert for the existing chat loop: ChatEngine never
# sends response_format at all, only extract_brief_fields does.
class _RejectsResponseFormat(FakeClient):
    def create(self, **kwargs):
        self.requests.append(kwargs)
        if len(self.requests) == 1:
            raise Boom("Unrecognized request argument supplied: response_format",
                       status_code=400)
        return FakeResponse(FakeMessage(content=_FULL_REPLY))
_degrade_client = _RejectsResponseFormat([])
_router_degrade = ProviderRouter([ALL_PROVIDERS[1]], {"groq": _degrade_client},
                                  discover_models=False)
_result_degrade = llm_client.extract_brief_fields("text", router=_router_degrade)
expect(len(_degrade_client.requests) == 2,
       f"one rejected attempt, one retry ({len(_degrade_client.requests)} calls made)")
expect("response_format" in _degrade_client.requests[0],
       "the first attempt DID ask for JSON mode")
expect("response_format" not in _degrade_client.requests[1],
       "...and the retry dropped exactly that param, nothing else")
expect(_result_degrade.fields["campaign_name"] == "Acme Launch",
       "the retry still succeeds and returns the real parsed fields")

print("\n-- the exact request sent to the model --")
sent = _client.requests[0]
expect(sent["messages"][0]["role"] == "system" and
       "Never invent a value" in sent["messages"][0]["content"],
       "the anti-hallucination system prompt is what actually gets sent")
expect(sent["messages"][1] == {"role": "user", "content": "(pasted brief text)"},
       "the pasted text goes through completely unmodified, as the user turn")
expect(sent.get("response_format") == {"type": "json_object"},
       "JSON mode is requested, not hoped for from prompting alone")
expect("tools" not in sent, "this is a plain completion -- no TOOL_SCHEMAS involved")

print("\n-- forbidden keys can never reach the form, even if the model sends them --")
_bad_reply = json.dumps({
    "campaign_name": "X", "source_files": "C:\\Users\\me\\video.mp4",
    "campaign_id": "not-for-you-to-pick",
})
_router2, _ = _extraction_router(_bad_reply)
_result2 = llm_client.extract_brief_fields("text", router=_router2)
expect("source_files" not in _result2.fields and "campaign_id" not in _result2.fields,
       "source_files/campaign_id are structurally absent from the output, "
       "not merely empty -- the model has no filesystem access and must "
       "never be trusted to propose a path")
expect(set(_result2.fields) == set(llm_client.EXTRACTION_KEYS),
       "the field set is exactly the declared schema, nothing more")

print("\n-- a partial response still fills in every key, none missing --")
_router3, _ = _extraction_router(json.dumps({"campaign_name": "Only This"}))
_result3 = llm_client.extract_brief_fields("text", router=_router3)
expect(_result3.fields["campaign_name"] == "Only This", "the one field present round-trips")
expect(_result3.fields["hashtags"] == "" and _result3.fields["duration"] == "",
       "every undeclared key defaults to empty rather than raising or vanishing")

print("\n-- empty or oversized paste never reaches a provider at all --")
try:
    llm_client.extract_brief_fields("", router=ProviderRouter([ALL_PROVIDERS[1]], {}))
    expect(False, "empty paste should have raised")
except llm_client.InvalidRequest as exc:
    expect("nothing to extract" in str(exc), f"clear reason given ({exc})")
try:
    llm_client.extract_brief_fields("   \n  ", router=ProviderRouter([ALL_PROVIDERS[1]], {}))
    expect(False, "whitespace-only paste should have raised")
except llm_client.InvalidRequest:
    expect(True, "whitespace-only is treated the same as empty")
_huge = "x" * (llm_client._EXTRACTION_MAX_CHARS + 1)
_client_should_not_be_called = FakeClient([FakeResponse(FakeMessage(content="{}"))])
_router4 = ProviderRouter([ALL_PROVIDERS[1]], {"groq": _client_should_not_be_called},
                           discover_models=False)
try:
    llm_client.extract_brief_fields(_huge, router=_router4)
    expect(False, "oversized paste should have raised")
except llm_client.InvalidRequest as exc:
    expect("characters" in str(exc), f"the limit is stated ({exc})")
expect(_client_should_not_be_called.requests == [],
       "an oversized paste is refused BEFORE spending a real request on it")

print("\n-- a model that does not return usable JSON fails honestly, not silently --")
for _bad_content, _why in [
    ("not json at all", "not JSON"),
    ("[1, 2, 3]", "valid JSON but not an object"),
    ("", "empty content"),
]:
    _rb, _ = _extraction_router(_bad_content)
    try:
        llm_client.extract_brief_fields("text", router=_rb)
        expect(False, f"should have raised for {_why!r}")
    except llm_client.UpstreamFailure as exc:
        expect("Nothing was pre-filled" in str(exc) or "usable structured" in str(exc),
               f"honest about what happened for {_why} ({exc})")

print("\n-- a real provider failure (e.g. chain exhaustion) is not hidden or re-labelled --")
# QuotaClient (defined above, already exercised against the real chat loop)
# raises with a real status_code=429, which is what is_quota_error() actually
# inspects -- a bare RuntimeError with "429" in its message text does not
# classify as a quota error at all, and a first version of this test using one
# proved that by raising UpstreamFailure instead of ProviderChainExhausted.
_router5 = ProviderRouter([ALL_PROVIDERS[1]], {"groq": QuotaClient([])}, discover_models=False)
try:
    llm_client.extract_brief_fields("text", router=_router5)
    expect(False, "should have raised when every tier is exhausted")
except llm_client.ProviderChainExhausted:
    expect(True, "the router's own, already-tested exhaustion error propagates "
                 "as itself -- not wrapped, not disguised as something else")

print("\n-- a non-primary tier answering is flagged, not silent --")
# A ONE-tier chain can never demonstrate this: its single provider IS
# chain[0] by definition, so it would report as primary regardless of which
# tier it is. Needs a real two-tier chain where the first genuinely fails.
_router6 = ProviderRouter(
    [ALL_PROVIDERS[1], ALL_PROVIDERS[2]],
    {"groq": QuotaClient([]),
     "openrouter": FakeClient([FakeResponse(FakeMessage(content=_FULL_REPLY))])},
    discover_models=False,
)
_result6 = llm_client.extract_brief_fields("text", router=_router6)
expect(_result6.provider_label == "OpenRouter",
       "Groq (chain[0]) was exhausted, so OpenRouter is who actually answered")
expect(_result6.provider_fallback is True,
       "OpenRouter answering when it is not chain[0] is correctly seen as a fallback")
expect("fallback provider" in _result6.notice and _result6.provider_label in _result6.notice,
       f"the notice names which tier actually answered ({_result6.notice!r})")


print("\n" + "=" * 60)
if fails:
    print(f"{len(fails)} FAILURE(S):")
    for f_ in fails:
        print("  " + f_)
    sys.exit(1)
print("All chat-loop tests passed.")
