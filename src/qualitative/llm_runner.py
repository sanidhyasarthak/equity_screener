from __future__ import annotations

import copy
import inspect
import json
import re
import time
from pathlib import Path
from typing import Any, Literal, Protocol

from pydantic import BaseModel, Field, ValidationError

from src.config import QualitativeConfig
from src.qualitative.quote_verifier import (
    CitedClaim,
    SeverityLevel,
    split_dossier_sections,
    verify_cited_models,
    verify_claims,
)

RiskLevel = Literal["LOW", "MEDIUM", "HIGH"]
BearRiskCategory = Literal[
    "GOVERNANCE",
    "ACCOUNTING",
    "MARGIN_CYCLE",
    "CAPITAL_ALLOCATION",
    "COMPETITIVE",
    "LEVERAGE_LIQUIDITY",
]
WinnerChoice = Literal["A", "B", "TIE"]

_FENCED_JSON_RE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL | re.IGNORECASE)
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+|\n+")


class BearRiskItem(BaseModel):
    title: str
    risk_category: BearRiskCategory = "GOVERNANCE"
    severity: SeverityLevel = "HIGH"
    explanation: str
    verbatim_quote: str
    doc_ref: str = ""
    verified: bool = False
    match_score: float = 0.0
    doc_ref_matched: bool = False


class Pass1MoatOutput(BaseModel):
    pricing_power_score: int = Field(default=3, ge=1, le=5)
    moat_durability_score: int = Field(default=3, ge=1, le=5)
    customer_concentration_risk: RiskLevel = "MEDIUM"
    margin_cycle_crowding_flag: bool = False
    cyclical_peak_risk: RiskLevel = "LOW"
    summary: str = ""
    claims: list[CitedClaim] = Field(default_factory=list)


class Pass2GovernanceOutput(BaseModel):
    rpt_cleanliness_score: int = Field(default=3, ge=1, le=5)
    auditor_caro_clean: bool = True
    contingent_liability_risk: RiskLevel = "LOW"
    subsidiary_leakage_risk: RiskLevel = "LOW"
    dilution_governance_risk: RiskLevel = "LOW"
    hard_red_flags: list[str] = Field(default_factory=list)
    summary: str = ""
    claims: list[CitedClaim] = Field(default_factory=list)


class Pass3GuidanceOutput(BaseModel):
    guidance_hit_rate_score: int = Field(default=3, ge=1, le=5)
    narrative_drift_detected: bool = False
    capex_execution_credibility: int = Field(default=3, ge=1, le=5)
    working_capital_candor: int = Field(default=3, ge=1, le=5)
    tracked_promises: list[str] = Field(default_factory=list)
    summary: str = ""
    claims: list[CitedClaim] = Field(default_factory=list)


class Pass4BearCaseOutput(BaseModel):
    top_3_bear_risks: list[BearRiskItem] = Field(default_factory=list)
    downside_severity_score: int = Field(default=3, ge=1, le=5)
    kill_switch_triggered: bool = False
    kill_switch_reason: str = ""
    bull_thesis_summary: str = ""


class PairwiseComparisonOutput(BaseModel):
    winner: WinnerChoice = "TIE"
    moat_durability_winner: WinnerChoice = "TIE"
    execution_credibility_winner: WinnerChoice = "TIE"
    downside_risk_winner: WinnerChoice = "TIE"
    confidence: float = Field(default=0.5, ge=0.0, le=1.0)
    rationale: str = ""


class PassTelemetry(BaseModel):
    pass_name: str
    elapsed_seconds: float
    prompt_tokens: int = 0
    gen_tokens: int = 0
    cache_reused: bool = False


class CompanyMultiPassResult(BaseModel):
    quarter_id: str
    ticker: str
    anon_id: str
    disclosure_tier: str
    model_id: str
    pass1_rubric: Pass1MoatOutput
    pass2_governance: Pass2GovernanceOutput
    pass3_guidance: Pass3GuidanceOutput
    pass4_bear_case: Pass4BearCaseOutput
    total_claims: int = 0
    verified_claims: int = 0
    rejected_claims: int = 0
    verified_quotes_pct: float = 0.0
    pass1_score: float = 0.0
    passed_pass1: bool = False
    rejection_reason: str = ""
    telemetry: list[PassTelemetry] = Field(default_factory=list)


class MLXBenchmarkResult(BaseModel):
    model_id: str
    dossier_tokens: int
    prefill_seconds: float
    prefill_tokens_per_sec: float
    pass_timings: list[PassTelemetry] = Field(default_factory=list)
    avg_pass_seconds: float
    cache_reused_passes: int
    peak_memory_gb: float | None = None


class LLMBackend(Protocol):
    model_id: str
    backend_name: str

    def prepare_prefix_cache(self, prefix_text: str) -> Any: ...

    def generate(
        self,
        prompt: str,
        *,
        prefix_cache: Any = None,
        system_prompt: str = "",
        max_tokens: int = 2048,
        temperature: float = 0.0,
    ) -> tuple[str, dict[str, Any]]: ...


def load_prompt_template(prompts_dir: Path | str, filename: str) -> str:
    path = Path(prompts_dir) / filename
    if not path.exists():
        raise FileNotFoundError(f"Prompt template not found: {path}")
    return path.read_text(encoding="utf-8").strip()


def extract_json_object(raw_text: str) -> dict[str, Any]:
    text = (raw_text or "").strip()
    if not text:
        raise ValueError("Empty LLM response; expected JSON object")

    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass

    fenced = _FENCED_JSON_RE.search(text)
    if fenced:
        try:
            parsed = json.loads(fenced.group(1))
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            pass

    start = text.find("{")
    if start == -1:
        raise ValueError(f"No JSON object found in LLM output: {text[:200]}")

    depth = 0
    in_string = False
    escape = False
    for idx in range(start, len(text)):
        ch = text[idx]
        if escape:
            escape = False
            continue
        if ch == "\\" and in_string:
            escape = True
            continue
        if ch == '"':
            in_string = not in_string
            continue
        if in_string:
            continue
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                candidate = text[start : idx + 1]
                parsed = json.loads(candidate)
                if isinstance(parsed, dict):
                    return parsed
                break
    raise ValueError(f"Failed to parse JSON object from LLM output: {text[:200]}")


_CHAT_PROMPT_SENTINEL = "<<__PASS_PROMPT_SLOT__>>"


def _clone_cache_value(val: Any) -> Any:
    if val is None:
        return None
    if isinstance(val, list):
        return [_clone_cache_value(item) for item in val]
    if isinstance(val, tuple):
        return tuple(_clone_cache_value(item) for item in val)
    try:
        import mlx.core as mx

        mx_array_type = getattr(mx, "array", None)
        if isinstance(mx_array_type, type) and isinstance(val, mx_array_type):
            return mx.array(val)
    except ImportError:
        pass
    try:
        return copy.deepcopy(val)
    except Exception:
        return val


def _clone_kv_cache(cache: Any) -> Any:
    if cache is None:
        return None
    cloned = []
    for layer in cache:
        layer_copy = copy.copy(layer)
        if hasattr(layer, "state"):
            layer_copy.state = _clone_cache_value(layer.state)
        elif hasattr(layer, "keys") and hasattr(layer, "values"):
            layer_copy.keys = _clone_cache_value(layer.keys)
            layer_copy.values = _clone_cache_value(layer.values)
        cloned.append(layer_copy)
    return cloned


def _encode_tokens(tokenizer: Any, text: str, *, add_special_tokens: bool) -> list[int]:
    try:
        params = inspect.signature(tokenizer.encode).parameters
    except (TypeError, ValueError):
        params = {}
    if "add_special_tokens" in params:
        return list(tokenizer.encode(text, add_special_tokens=add_special_tokens))
    return list(tokenizer.encode(text))


def _supports_no_special_tokens(tokenizer: Any) -> bool:
    try:
        return "add_special_tokens" in inspect.signature(tokenizer.encode).parameters
    except (TypeError, ValueError):
        return False


class MLXLocalLLMBackend:
    backend_name = "mlx"

    def __init__(
        self,
        model_id: str,
        *,
        prefill_step_size: int = 2048,
    ) -> None:
        self.model_id = model_id
        self._prefill_step_size = prefill_step_size
        self._model: Any = None
        self._tokenizer: Any = None

    def _ensure_loaded(self) -> tuple[Any, Any]:
        if self._model is not None and self._tokenizer is not None:
            return self._model, self._tokenizer
        try:
            import mlx_lm
        except ImportError as exc:
            raise RuntimeError(
                "mlx-lm is required for local Apple Silicon inference. "
                "Install optional qualitative dependencies with: uv sync --extra qualitative"
            ) from exc
        loaded = mlx_lm.load(self.model_id)
        self._model, self._tokenizer = loaded[0], loaded[1]
        return self._model, self._tokenizer

    def _build_chat_prefix_and_tail(
        self,
        tokenizer: Any,
        prefix_text: str,
        system_prompt: str = "",
    ) -> tuple[str, str, bool]:
        apply_tpl = getattr(tokenizer, "apply_chat_template", None)
        if not callable(apply_tpl):
            return prefix_text, "", False
        messages: list[dict[str, str]] = []
        if system_prompt:
            messages.append({"role": "system", "content": system_prompt})
        messages.append({"role": "user", "content": f"{prefix_text}\n\n{_CHAT_PROMPT_SENTINEL}"})
        try:
            rendered = str(apply_tpl(messages, tokenize=False, add_generation_prompt=True))
        except Exception:
            return prefix_text, "", False
        if _CHAT_PROMPT_SENTINEL not in rendered:
            return prefix_text, "", False
        chat_prefix, chat_tail = rendered.split(_CHAT_PROMPT_SENTINEL, 1)
        return chat_prefix, chat_tail, True

    def prepare_prefix_cache(self, prefix_text: str) -> dict[str, Any]:
        model, tokenizer = self._ensure_loaded()
        chat_prefix, chat_tail, uses_chat = self._build_chat_prefix_and_tail(tokenizer, prefix_text)
        prompt_ids = _encode_tokens(tokenizer, chat_prefix, add_special_tokens=not uses_chat)
        try:
            import mlx.core as mx
            from mlx_lm.models.cache import make_prompt_cache
        except ImportError:
            return {
                "prefix_text": prefix_text,
                "chat_tail": chat_tail,
                "uses_chat_template": uses_chat,
                "cache": None,
                "prompt_tokens": len(prompt_ids),
                "prefill_seconds": 0.0,
            }

        t0 = time.perf_counter()
        cache = make_prompt_cache(model)
        tokens_arr = mx.array([prompt_ids])
        total = tokens_arr.shape[1]
        step = max(128, self._prefill_step_size)
        for offset in range(0, total, step):
            chunk = tokens_arr[:, offset : min(offset + step, total)]
            model(chunk, cache=cache)
            mx.eval([c.state for c in cache if hasattr(c, "state")])
        elapsed = time.perf_counter() - t0
        return {
            "prefix_text": prefix_text,
            "chat_tail": chat_tail,
            "uses_chat_template": uses_chat,
            "cache": cache,
            "prompt_tokens": len(prompt_ids),
            "prefill_seconds": elapsed,
        }

    def release_prefix_cache(self, prefix_cache: Any) -> None:
        if isinstance(prefix_cache, dict):
            prefix_cache.clear()
        try:
            import mlx.core as mx

            if hasattr(mx, "clear_cache"):
                mx.clear_cache()
            elif hasattr(mx, "metal") and hasattr(mx.metal, "clear_cache"):
                mx.metal.clear_cache()
        except ImportError:
            pass

    def _format_standalone_prompt(
        self, tokenizer: Any, prompt: str, system_prompt: str = ""
    ) -> str:
        apply_tpl = getattr(tokenizer, "apply_chat_template", None)
        if not callable(apply_tpl):
            return f"{system_prompt}\n\n{prompt}".strip() if system_prompt else prompt
        messages: list[dict[str, str]] = []
        if system_prompt:
            messages.append({"role": "system", "content": system_prompt})
        messages.append({"role": "user", "content": prompt})
        try:
            return str(apply_tpl(messages, tokenize=False, add_generation_prompt=True))
        except Exception:
            return f"{system_prompt}\n\n{prompt}".strip() if system_prompt else prompt

    def generate(
        self,
        prompt: str,
        *,
        prefix_cache: Any = None,
        system_prompt: str = "",
        max_tokens: int = 2048,
        temperature: float = 0.0,
    ) -> tuple[str, dict[str, Any]]:
        import mlx_lm

        model, tokenizer = self._ensure_loaded()
        full_suffix = f"{system_prompt}\n\n{prompt}".strip() if system_prompt else prompt
        gen_sig = inspect.signature(mlx_lm.generate)
        gen_params = gen_sig.parameters

        kwargs: dict[str, Any] = {"max_tokens": max_tokens}
        if "temp" in gen_params:
            kwargs["temp"] = temperature
        elif "sampler" in gen_params:
            try:
                from mlx_lm.sample_utils import make_sampler

                kwargs["sampler"] = make_sampler(temp=temperature)
            except ImportError:
                pass

        cache_reused = False
        prompt_arg: str | list[int]
        if (
            isinstance(prefix_cache, dict)
            and prefix_cache.get("cache") is not None
            and "prompt_cache" in gen_params
        ):
            kwargs["prompt_cache"] = _clone_kv_cache(prefix_cache["cache"])
            cache_reused = True
            chat_tail = str(prefix_cache.get("chat_tail") or "")
            effective_prompt = (
                f"{full_suffix}{chat_tail}"
                if prefix_cache.get("uses_chat_template")
                else full_suffix
            )
            if _supports_no_special_tokens(tokenizer):
                suffix_ids = _encode_tokens(tokenizer, effective_prompt, add_special_tokens=False)
                prompt_arg = suffix_ids
                prompt_tokens = len(suffix_ids)
            else:
                prompt_arg = effective_prompt
                prompt_tokens = len(tokenizer.encode(effective_prompt))
        elif isinstance(prefix_cache, dict) and prefix_cache.get("prefix_text"):
            combined = f"{prefix_cache['prefix_text']}\n\n{prompt}"
            effective_prompt = self._format_standalone_prompt(tokenizer, combined, system_prompt)
            prompt_arg = effective_prompt
            prompt_tokens = len(tokenizer.encode(effective_prompt))
        else:
            effective_prompt = self._format_standalone_prompt(tokenizer, prompt, system_prompt)
            prompt_arg = effective_prompt
            prompt_tokens = len(tokenizer.encode(effective_prompt))

        t0 = time.perf_counter()
        raw_out = mlx_lm.generate(model, tokenizer, prompt=prompt_arg, **kwargs)
        elapsed = time.perf_counter() - t0
        gen_tokens = len(tokenizer.encode(raw_out))
        return str(raw_out), {
            "elapsed_seconds": elapsed,
            "prompt_tokens": prompt_tokens,
            "gen_tokens": gen_tokens,
            "cache_reused": cache_reused,
        }


def _split_dossier_blocks(dossier: str) -> list[tuple[str, str]]:
    sections = split_dossier_sections(dossier)
    if not sections:
        return [("DOSSIER", dossier)]
    return [(hdr.split("|", 1)[0].strip() if hdr else "DOSSIER", body) for hdr, body in sections]


def _extract_fact_sheet_dict(dossier: str) -> dict[str, Any]:
    for doc_ref, body in _split_dossier_blocks(dossier):
        if "VERIFIED_FACT_SHEET" in doc_ref.upper():
            try:
                return extract_json_object(body)
            except ValueError:
                return {}
    return {}


def _find_matching_sentence(
    blocks: list[tuple[str, str]],
    keywords: tuple[str, ...],
    *,
    preferred_doc_hints: tuple[str, ...] = (),
) -> tuple[str, str]:
    ordered = list(blocks)
    if preferred_doc_hints:
        ordered.sort(
            key=lambda item: (
                0 if any(h in item[0].upper() for h in preferred_doc_hints) else 1,
                0,
            )
        )
    for doc_ref, body in ordered:
        if "VERIFIED_FACT_SHEET" in doc_ref.upper():
            continue
        for raw_sent in _SENTENCE_SPLIT_RE.split(body):
            sent = raw_sent.strip()
            if len(sent) < 20 or len(sent) > 360:
                continue
            low = sent.lower()
            if any(kw in low for kw in keywords):
                return sent, doc_ref
    for doc_ref, body in ordered:
        if "VERIFIED_FACT_SHEET" in doc_ref.upper():
            continue
        for raw_sent in _SENTENCE_SPLIT_RE.split(body):
            sent = raw_sent.strip()
            if 24 <= len(sent) <= 360:
                return sent, doc_ref
    return "", ""


class HeuristicDryRunBackend:
    backend_name = "heuristic"

    def __init__(self, model_id: str = "heuristic-dry-run-v1") -> None:
        self.model_id = model_id

    def prepare_prefix_cache(self, prefix_text: str) -> dict[str, Any]:
        t0 = time.perf_counter()
        blocks = _split_dossier_blocks(prefix_text)
        fact_sheet = _extract_fact_sheet_dict(prefix_text)
        return {
            "prefix_text": prefix_text,
            "blocks": blocks,
            "fact_sheet": fact_sheet,
            "prompt_tokens": max(1, len(prefix_text.split())),
            "prefill_seconds": time.perf_counter() - t0,
        }

    def _analyze_pass1(
        self, blocks: list[tuple[str, str]], fact_sheet: dict[str, Any]
    ) -> dict[str, Any]:
        full_text = "\n".join(body for ref, body in blocks if "VERIFIED_FACT_SHEET" not in ref)
        low = full_text.lower()
        cycle = fact_sheet.get("cycle_and_cashflow_checks") or {}
        crowding = bool(cycle.get("margin_cycle_crowding_flag", False))

        strong_moat_hits = sum(
            1
            for kw in (
                "pricing power",
                "pass through",
                "pass-through",
                "switching cost",
                "market leadership",
                "branded",
                "volume expansion",
                "operating leverage",
                "repeat orders",
                "long-term contract",
                "high gross margin",
                "moat",
            )
            if kw in low
        )
        weak_moat_hits = sum(
            1
            for kw in (
                "commodit",
                "intense price competition",
                "margin collapse",
                "pricing pressure",
                "customer loss",
                "tender",
                "single customer",
                "cyclical peak",
                "oversupply",
            )
            if kw in low
        )

        pricing_score = max(
            1,
            min(
                5,
                3
                + (1 if strong_moat_hits >= 2 else 0)
                + (1 if strong_moat_hits >= 4 else 0)
                - (1 if weak_moat_hits >= 1 else 0)
                - (1 if weak_moat_hits >= 3 else 0),
            ),
        )
        moat_score = max(
            1,
            min(
                5,
                3
                + (1 if strong_moat_hits >= 2 else 0)
                + (1 if strong_moat_hits >= 5 else 0)
                - (1 if weak_moat_hits >= 2 else 0)
                - (1 if weak_moat_hits >= 4 else 0),
            ),
        )

        conc_risk: RiskLevel = (
            "HIGH"
            if any(
                k in low
                for k in ("single customer", "top client accounts for", "customer concentration")
            )
            else (
                "LOW"
                if any(
                    k in low for k in ("diversified", "broad customer", "export diversification")
                )
                else "MEDIUM"
            )
        )
        cyc_risk: RiskLevel = (
            "HIGH"
            if crowding or any(k in low for k in ("cyclical peak", "windfall spread", "oversupply"))
            else ("MEDIUM" if "raw material volatility" in low else "LOW")
        )

        claims: list[dict[str, Any]] = []
        q1, r1 = _find_matching_sentence(
            blocks,
            ("pricing", "pass-through", "pass through", "margin", "volume", "brand", "competition"),
            preferred_doc_hints=("CONCALL", "AR", "PPT"),
        )
        if q1:
            claims.append(
                {
                    "claim": "Pricing power and margin profile audited from disclosures.",
                    "verbatim_quote": q1,
                    "doc_ref": r1,
                    "severity": "HIGH" if pricing_score <= 2 else "LOW",
                }
            )
        q2, r2 = _find_matching_sentence(
            blocks,
            ("customer", "diversif", "export", "distribution", "demand", "market share"),
            preferred_doc_hints=("AR", "CONCALL"),
        )
        if q2 and q2 != q1:
            claims.append(
                {
                    "claim": "Customer mix and business durability verified from filing narrative.",
                    "verbatim_quote": q2,
                    "doc_ref": r2,
                    "severity": "HIGH" if conc_risk == "HIGH" else "LOW",
                }
            )

        return {
            "pricing_power_score": pricing_score,
            "moat_durability_score": moat_score,
            "customer_concentration_risk": conc_risk,
            "margin_cycle_crowding_flag": crowding,
            "cyclical_peak_risk": cyc_risk,
            "summary": (
                f"Pricing power {pricing_score}/5, moat {moat_score}/5, "
                f"concentration risk {conc_risk}, crowding={crowding}."
            ),
            "claims": claims,
        }

    def _analyze_pass2(
        self, blocks: list[tuple[str, str]], fact_sheet: dict[str, Any]
    ) -> dict[str, Any]:
        full_text = "\n".join(body for ref, body in blocks if "VERIFIED_FACT_SHEET" not in ref)
        low = full_text.lower()
        flags = fact_sheet.get("accounting_and_forensic_flags") or {}
        auditor_info = flags.get("auditor_flags") or {}

        auditor_bad = (
            bool(auditor_info.get("qualified_opinion"))
            or bool(auditor_info.get("auditor_resigned"))
            or bool(auditor_info.get("going_concern_doubt"))
            or any(
                kw in low
                for kw in (
                    "auditor resigned",
                    "resignation of statutory auditor",
                    "qualified opinion",
                    "adverse opinion",
                    "section 143(12)",
                    "material uncertainty exists that may cast significant doubt",
                    "insufficient audit evidence",
                )
            )
        )
        rpt_bad = any(
            kw in low
            for kw in (
                "without formal repayment",
                "without collateral",
                "fund diversion",
                "shell entit",
                "promoter-controlled",
                "unauthorized guarantee",
                "inter-corporate deposit",
                "unsecured advance to promoter",
                "siphoning",
            )
        )
        rpt_clean = any(
            kw in low
            for kw in ("arm's length", "arms length", "audit committee", "no related party loans")
        )
        rpt_score = 1 if rpt_bad else (5 if rpt_clean and not auditor_bad else 3)

        sub_risk: RiskLevel = (
            "HIGH"
            if bool(flags.get("subsidiary_divergence_flag")) or "offshore subsidiary" in low
            else "LOW"
        )
        dil_risk: RiskLevel = (
            "HIGH"
            if bool(flags.get("governance_dilution_flag"))
            or bool(flags.get("ndu_encumbrance_flag"))
            or any(
                k in low
                for k in ("preferential allotment", "warrant conversion", "pledge invocation")
            )
            else "LOW"
        )
        cont_risk: RiskLevel = (
            "HIGH"
            if any(
                k in low
                for k in (
                    "undisclosed guarantee",
                    "corporate guarantee",
                    "sebi order",
                    "defaulted on commercial paper",
                )
            )
            else (
                "MEDIUM"
                if "contingent liabilit" in low and "adequately covered" not in low
                else "LOW"
            )
        )

        hard_red_flags: list[str] = []
        if auditor_bad:
            hard_red_flags.append("AUDITOR_CARO_FAILURE")
        if rpt_bad:
            hard_red_flags.append("ADVERSE_RPT_ADVANCES")
        if sub_risk == "HIGH":
            hard_red_flags.append("SUBSIDIARY_DIVERGENCE_RISK")
        if dil_risk == "HIGH":
            hard_red_flags.append("DILUTION_OR_ENCUMBRANCE_RISK")

        claims: list[dict[str, Any]] = []
        q1, r1 = _find_matching_sentence(
            blocks,
            ("auditor", "caro", "unmodified", "qualified", "resign", "going concern"),
            preferred_doc_hints=("AR",),
        )
        if q1:
            claims.append(
                {
                    "claim": "Auditor opinion and CARO findings verified from Annual Report.",
                    "verbatim_quote": q1,
                    "doc_ref": r1,
                    "severity": "CRITICAL" if auditor_bad else "LOW",
                }
            )
        q2, r2 = _find_matching_sentence(
            blocks,
            ("related party", "arm's length", "promoter", "subsidiary", "guarantee", "contingent"),
            preferred_doc_hints=("AR",),
        )
        if q2 and q2 != q1:
            claims.append(
                {
                    "claim": "Related-party and contingent-liability posture audited.",
                    "verbatim_quote": q2,
                    "doc_ref": r2,
                    "severity": "CRITICAL" if rpt_bad else "LOW",
                }
            )

        return {
            "rpt_cleanliness_score": rpt_score,
            "auditor_caro_clean": not auditor_bad,
            "contingent_liability_risk": cont_risk,
            "subsidiary_leakage_risk": sub_risk,
            "dilution_governance_risk": dil_risk,
            "hard_red_flags": hard_red_flags,
            "summary": (
                f"RPT score {rpt_score}/5, auditor_clean={not auditor_bad}, "
                f"hard_red_flags={len(hard_red_flags)}."
            ),
            "claims": claims,
        }

    def _analyze_pass3(
        self, blocks: list[tuple[str, str]], fact_sheet: dict[str, Any]
    ) -> dict[str, Any]:
        full_text = "\n".join(body for ref, body in blocks if "VERIFIED_FACT_SHEET" not in ref)
        low = full_text.lower()
        cycle = fact_sheet.get("cycle_and_cashflow_checks") or {}
        rec_delta = cycle.get("receivable_days_yoy_delta")
        cfo_ebitda = cycle.get("cfo_to_ebitda_3y")

        drift = any(
            kw in low
            for kw in (
                "revised downward",
                "deferred again",
                "shifted focus away from",
                "evaded",
                "delayed commissioning",
                "could not reconcile",
                "temporary spillover",
                "missed guidance",
                "unable to collect",
            )
        )
        positive_exec = any(
            kw in low
            for kw in (
                "on schedule",
                "maintained gross margins",
                "net debt declined",
                "working capital improved",
                "met guidance",
                "ahead of schedule",
                "steady demand",
            )
        )
        poor_wc = (
            (isinstance(rec_delta, (int, float)) and rec_delta > 15.0)
            or (isinstance(cfo_ebitda, (int, float)) and cfo_ebitda < 0.45)
            or any(
                kw in low
                for kw in (
                    "receivables ballooned",
                    "stretched working capital",
                    "negative operating cash",
                )
            )
        )

        hit_rate = 1 if drift else (4 if positive_exec else 3)
        capex_cred = 2 if drift else (4 if positive_exec else 3)
        wc_candor = 1 if poor_wc else (4 if positive_exec else 3)

        claims: list[dict[str, Any]] = []
        q1, r1 = _find_matching_sentence(
            blocks,
            (
                "guidance",
                "margin",
                "working capital",
                "receivable",
                "capex",
                "commission",
                "demand",
            ),
            preferred_doc_hints=("CONCALL", "PPT"),
        )
        if q1:
            claims.append(
                {
                    "claim": "Concall guidance and working-capital commentary cross-checked.",
                    "verbatim_quote": q1,
                    "doc_ref": r1,
                    "severity": "HIGH" if (drift or poor_wc) else "LOW",
                }
            )

        return {
            "guidance_hit_rate_score": hit_rate,
            "narrative_drift_detected": drift,
            "capex_execution_credibility": capex_cred,
            "working_capital_candor": wc_candor,
            "tracked_promises": [q1[:140]] if q1 else [],
            "summary": (
                f"Guidance hit-rate {hit_rate}/5, drift={drift}, "
                f"working capital candor {wc_candor}/5."
            ),
            "claims": claims,
        }

    def _analyze_pass4(
        self, blocks: list[tuple[str, str]], fact_sheet: dict[str, Any]
    ) -> dict[str, Any]:
        full_text = "\n".join(body for ref, body in blocks if "VERIFIED_FACT_SHEET" not in ref)
        low = full_text.lower()
        flags = fact_sheet.get("accounting_and_forensic_flags") or {}
        cycle = fact_sheet.get("cycle_and_cashflow_checks") or {}

        severe_hits: list[str] = []
        if any(
            kw in low
            for kw in (
                "auditor resigned",
                "qualified opinion",
                "insufficient audit evidence",
                "section 143(12)",
            )
        ):
            severe_hits.append("Auditor integrity breakdown")
        if any(
            kw in low
            for kw in (
                "without formal repayment",
                "fund diversion",
                "shell entit",
                "unauthorized guarantee",
                "siphoning",
                "sebi order",
            )
        ):
            severe_hits.append("Severe RPT / fund diversion risk")
        if any(
            kw in low
            for kw in ("pledge invocation", "defaulted on commercial paper", "debt default")
        ):
            severe_hits.append("Acute liquidity / pledge spiral")

        kill_triggered = bool(severe_hits)
        downside = (
            5
            if kill_triggered
            else (
                4
                if bool(flags.get("subsidiary_divergence_flag"))
                or bool(cycle.get("margin_cycle_crowding_flag"))
                else 2
            )
        )

        risk_specs: list[tuple[str, BearRiskCategory, SeverityLevel, tuple[str, ...]]] = [
            (
                "Governance, Auditor & RPT Integrity Risk",
                "GOVERNANCE",
                "CRITICAL" if kill_triggered else "MEDIUM",
                (
                    "related party",
                    "auditor",
                    "promoter",
                    "guarantee",
                    "sebi",
                    "pledge",
                    "subsidiary",
                ),
            ),
            (
                "Working Capital & Cash-Conversion Stress",
                "ACCOUNTING",
                "HIGH" if "receivable" in low or "cash" in low else "MEDIUM",
                ("receivable", "working capital", "cash", "debt", "contingent"),
            ),
            (
                "Margin-Cycle & Competitive Normalization Risk",
                "MARGIN_CYCLE",
                "HIGH" if bool(cycle.get("margin_cycle_crowding_flag")) else "LOW",
                ("margin", "pricing", "competition", "demand", "capacity", "raw material"),
            ),
        ]

        bear_risks: list[dict[str, Any]] = []
        used_quotes: set[str] = set()
        for title, category, severity, kws in risk_specs:
            quote, doc_ref = _find_matching_sentence(blocks, kws)
            if quote and quote in used_quotes:
                quote, doc_ref = _find_matching_sentence(blocks, ("company_", "crore", "fy"))
            if quote:
                used_quotes.add(quote)
                bear_risks.append(
                    {
                        "title": title,
                        "risk_category": category,
                        "severity": severity,
                        "explanation": (
                            f"Forensic monitoring required on {title.lower()} "
                            "based on verified disclosures."
                        ),
                        "verbatim_quote": quote,
                        "doc_ref": doc_ref,
                    }
                )

        bull_quote, _ = _find_matching_sentence(
            blocks,
            (
                "operating leverage",
                "volume expansion",
                "net debt declined",
                "maintained gross margins",
            ),
        )
        bull_summary = (
            f"Verified filings indicate operational execution: {bull_quote[:180]}"
            if bull_quote and not kill_triggered
            else "Limited verified bull evidence relative to forensic and execution risks."
        )

        return {
            "top_3_bear_risks": bear_risks[:3],
            "downside_severity_score": downside,
            "kill_switch_triggered": kill_triggered,
            "kill_switch_reason": "; ".join(severe_hits),
            "bull_thesis_summary": bull_summary,
        }

    def _analyze_pairwise(self, prompt: str) -> dict[str, Any]:
        score_matches = re.findall(r"PASS1_RUBRIC_SCORE:\s*([0-9]+(?:\.[0-9]+)?)", prompt)
        moat_matches = re.findall(r"MOAT_DURABILITY_SCORE:\s*([0-9]+)", prompt)
        gov_matches = re.findall(r"RPT_CLEANLINESS_SCORE:\s*([0-9]+)", prompt)
        down_matches = re.findall(r"DOWNSIDE_SEVERITY_SCORE:\s*([0-9]+)", prompt)

        if len(score_matches) >= 2:
            sa, sb = float(score_matches[0]), float(score_matches[1])
        else:
            sa, sb = 50.0, 50.0

        def _pick(
            va: float, vb: float, *, higher_better: bool = True, eps: float = 0.5
        ) -> WinnerChoice:
            diff = (va - vb) if higher_better else (vb - va)
            if diff > eps:
                return "A"
            if diff < -eps:
                return "B"
            return "TIE"

        winner = _pick(sa, sb, higher_better=True, eps=0.5)
        moat_w = (
            _pick(float(moat_matches[0]), float(moat_matches[1]), eps=0.1)
            if len(moat_matches) >= 2
            else winner
        )
        exec_w = (
            _pick(float(gov_matches[0]), float(gov_matches[1]), eps=0.1)
            if len(gov_matches) >= 2
            else winner
        )
        down_w = (
            _pick(float(down_matches[0]), float(down_matches[1]), higher_better=False, eps=0.1)
            if len(down_matches) >= 2
            else winner
        )
        gap = abs(sa - sb)
        conf = round(min(0.95, 0.5 + gap / 40.0), 2)
        return {
            "winner": winner,
            "moat_durability_winner": moat_w,
            "execution_credibility_winner": exec_w,
            "downside_risk_winner": down_w,
            "confidence": conf,
            "rationale": f"Verified rubric comparison favors {winner} (score delta {gap:.2f}).",
        }

    def generate(
        self,
        prompt: str,
        *,
        prefix_cache: Any = None,
        system_prompt: str = "",
        max_tokens: int = 2048,
        temperature: float = 0.0,
    ) -> tuple[str, dict[str, Any]]:
        t0 = time.perf_counter()
        low_prompt = prompt.lower()
        cache_reused = isinstance(prefix_cache, dict) and bool(prefix_cache.get("blocks"))
        blocks = prefix_cache.get("blocks", []) if isinstance(prefix_cache, dict) else []
        fact_sheet = prefix_cache.get("fact_sheet", {}) if isinstance(prefix_cache, dict) else {}

        if "candidate a" in low_prompt and "candidate b" in low_prompt:
            payload = self._analyze_pairwise(prompt)
        elif "pass 1 objective" in low_prompt or "pricing_power_score" in low_prompt:
            payload = self._analyze_pass1(blocks, fact_sheet)
        elif "pass 2 objective" in low_prompt or "rpt_cleanliness_score" in low_prompt:
            payload = self._analyze_pass2(blocks, fact_sheet)
        elif "pass 3 objective" in low_prompt or "guidance_hit_rate_score" in low_prompt:
            payload = self._analyze_pass3(blocks, fact_sheet)
        elif "pass 4 objective" in low_prompt or "top_3_bear_risks" in low_prompt:
            payload = self._analyze_pass4(blocks, fact_sheet)
        else:
            payload = {}

        out = json.dumps(payload, indent=2)
        return out, {
            "elapsed_seconds": time.perf_counter() - t0,
            "prompt_tokens": max(1, len(prompt.split())),
            "gen_tokens": max(1, len(out.split())),
            "cache_reused": cache_reused,
        }


def create_llm_backend(
    cfg: QualitativeConfig, *, backend_override: str | None = None
) -> LLMBackend:
    choice = (backend_override or cfg.llm_backend).strip().lower()
    if choice == "mlx":
        return MLXLocalLLMBackend(cfg.mlx_model)
    if choice == "heuristic":
        return HeuristicDryRunBackend()
    raise ValueError(f"Unsupported LLM backend: {choice!r} (expected 'mlx' or 'heuristic')")


def generate_structured_output[TModel: BaseModel](
    backend: LLMBackend,
    prompt: str,
    schema: type[TModel],
    *,
    prefix_cache: Any = None,
    system_prompt: str = "",
    max_tokens: int = 2048,
    temperature: float = 0.0,
    max_retries: int = 2,
) -> tuple[TModel, dict[str, Any]]:
    last_error: Exception | None = None
    active_prompt = prompt
    total_meta: dict[str, Any] = {
        "elapsed_seconds": 0.0,
        "prompt_tokens": 0,
        "gen_tokens": 0,
        "cache_reused": False,
    }
    for attempt in range(max_retries + 1):
        raw_text, meta = backend.generate(
            active_prompt,
            prefix_cache=prefix_cache,
            system_prompt=system_prompt,
            max_tokens=max_tokens,
            temperature=temperature,
        )
        total_meta["elapsed_seconds"] += float(meta.get("elapsed_seconds", 0.0))
        total_meta["prompt_tokens"] = int(meta.get("prompt_tokens", 0))
        total_meta["gen_tokens"] += int(meta.get("gen_tokens", 0))
        total_meta["cache_reused"] = bool(meta.get("cache_reused", False))
        try:
            obj = extract_json_object(raw_text)
            return schema.model_validate(obj), total_meta
        except (ValueError, ValidationError) as exc:
            last_error = exc
            if attempt < max_retries:
                active_prompt = (
                    f"{prompt}\n\n"
                    f"PREVIOUS OUTPUT FAILED VALIDATION ({exc}). "
                    "Return ONLY a single valid JSON object matching the exact schema."
                )
    raise ValueError(f"Failed structured generation for {schema.__name__}: {last_error}")


def compute_pass1_rubric_score(
    pass1: Pass1MoatOutput,
    pass2: Pass2GovernanceOutput,
    pass3: Pass3GuidanceOutput,
    pass4: Pass4BearCaseOutput,
    *,
    total_claims: int,
    verified_quotes_pct: float,
) -> float:
    base = (
        (pass1.pricing_power_score / 5.0) * 18.0
        + (pass1.moat_durability_score / 5.0) * 18.0
        + (pass2.rpt_cleanliness_score / 5.0) * 20.0
        + (pass3.guidance_hit_rate_score / 5.0) * 16.0
        + (pass3.capex_execution_credibility / 5.0) * 10.0
        + (pass3.working_capital_candor / 5.0) * 10.0
        + (8.0 if pass2.auditor_caro_clean else 0.0)
    )

    penalties = 0.0
    if not pass2.auditor_caro_clean:
        penalties += 25.0
    if pass4.kill_switch_triggered:
        penalties += 35.0
    if pass1.margin_cycle_crowding_flag:
        penalties += 10.0

    risk_map = {"LOW": 0.0, "MEDIUM": 3.5, "HIGH": 9.0}
    penalties += risk_map[pass1.cyclical_peak_risk]
    penalties += risk_map[pass1.customer_concentration_risk] * 0.9
    penalties += risk_map[pass2.contingent_liability_risk] * 0.9
    penalties += risk_map[pass2.subsidiary_leakage_risk] * 1.2
    penalties += risk_map[pass2.dilution_governance_risk] * 1.1

    if pass3.narrative_drift_detected:
        penalties += 10.0
    penalties += max(0, pass4.downside_severity_score - 1) * 3.0
    penalties += min(20.0, len(pass2.hard_red_flags) * 6.0)
    if total_claims > 0 and verified_quotes_pct < 60.0:
        penalties += 10.0

    score = max(0.0, min(100.0, base - penalties))
    return round(score, 2)


def run_multipass_evaluation(
    *,
    quarter_id: str,
    ticker: str,
    anon_id: str,
    disclosure_tier: str,
    dossier_markdown: str,
    backend: LLMBackend,
    cfg: QualitativeConfig,
) -> CompanyMultiPassResult:
    p1_tmpl = load_prompt_template(cfg.prompts_dir, "pass1_moat_biz.txt")
    p2_tmpl = load_prompt_template(cfg.prompts_dir, "pass2_governance.txt")
    p3_tmpl = load_prompt_template(cfg.prompts_dir, "pass3_guidance_audit.txt")
    p4_tmpl = load_prompt_template(cfg.prompts_dir, "pass4_bear_case.txt")

    prefix_cache = backend.prepare_prefix_cache(dossier_markdown)
    telemetry: list[PassTelemetry] = []
    try:
        p1_raw, m1 = generate_structured_output(
            backend,
            p1_tmpl,
            Pass1MoatOutput,
            prefix_cache=prefix_cache,
            max_tokens=cfg.mlx_max_tokens,
            temperature=cfg.mlx_temperature,
        )
        telemetry.append(PassTelemetry(pass_name="pass1_moat_biz", **m1))

        p2_raw, m2 = generate_structured_output(
            backend,
            p2_tmpl,
            Pass2GovernanceOutput,
            prefix_cache=prefix_cache,
            max_tokens=cfg.mlx_max_tokens,
            temperature=cfg.mlx_temperature,
        )
        telemetry.append(PassTelemetry(pass_name="pass2_governance", **m2))

        p3_raw, m3 = generate_structured_output(
            backend,
            p3_tmpl,
            Pass3GuidanceOutput,
            prefix_cache=prefix_cache,
            max_tokens=cfg.mlx_max_tokens,
            temperature=cfg.mlx_temperature,
        )
        telemetry.append(PassTelemetry(pass_name="pass3_guidance_audit", **m3))

        p4_raw, m4 = generate_structured_output(
            backend,
            p4_tmpl,
            Pass4BearCaseOutput,
            prefix_cache=prefix_cache,
            max_tokens=cfg.mlx_max_tokens,
            temperature=cfg.mlx_temperature,
        )
        telemetry.append(PassTelemetry(pass_name="pass4_bear_case", **m4))
    finally:
        release_fn = getattr(backend, "release_prefix_cache", None)
        if callable(release_fn):
            release_fn(prefix_cache)

    v1 = verify_claims(p1_raw.claims, dossier_markdown, fuzzy_threshold=cfg.quote_fuzzy_threshold)
    v2 = verify_claims(p2_raw.claims, dossier_markdown, fuzzy_threshold=cfg.quote_fuzzy_threshold)
    v3 = verify_claims(p3_raw.claims, dossier_markdown, fuzzy_threshold=cfg.quote_fuzzy_threshold)
    kept_risks, discarded_risks = verify_cited_models(
        p4_raw.top_3_bear_risks,
        dossier_markdown,
        fuzzy_threshold=cfg.quote_fuzzy_threshold,
    )

    p1_clean = p1_raw.model_copy(update={"claims": v1.kept})
    p2_clean = p2_raw.model_copy(update={"claims": v2.kept})
    p3_clean = p3_raw.model_copy(update={"claims": v3.kept})
    p4_clean = p4_raw.model_copy(update={"top_3_bear_risks": kept_risks[:3]})

    total_claims = (
        v1.total_claims + v2.total_claims + v3.total_claims + len(p4_raw.top_3_bear_risks)
    )
    verified_claims = v1.verified_claims + v2.verified_claims + v3.verified_claims + len(kept_risks)
    rejected_claims = (
        v1.rejected_claims + v2.rejected_claims + v3.rejected_claims + len(discarded_risks)
    )
    verified_pct = round((verified_claims / total_claims) * 100.0, 2) if total_claims > 0 else 0.0

    score = compute_pass1_rubric_score(
        p1_clean,
        p2_clean,
        p3_clean,
        p4_clean,
        total_claims=total_claims,
        verified_quotes_pct=verified_pct,
    )

    return CompanyMultiPassResult(
        quarter_id=quarter_id,
        ticker=ticker.strip().upper(),
        anon_id=anon_id,
        disclosure_tier=disclosure_tier,
        model_id=backend.model_id,
        pass1_rubric=p1_clean,
        pass2_governance=p2_clean,
        pass3_guidance=p3_clean,
        pass4_bear_case=p4_clean,
        total_claims=total_claims,
        verified_claims=verified_claims,
        rejected_claims=rejected_claims,
        verified_quotes_pct=verified_pct,
        pass1_score=score,
        telemetry=telemetry,
    )


def _summarize_rejection_reason(res: CompanyMultiPassResult) -> str:
    if res.pass4_bear_case.kill_switch_triggered:
        detail = res.pass4_bear_case.kill_switch_reason or "Forensic kill-switch triggered"
        return f"KILL_SWITCH: {detail}"
    if not res.pass2_governance.auditor_caro_clean:
        return "AUDITOR_CARO_FAILURE: Qualified/resigned auditor or CARO red flag"
    reasons: list[str] = []
    if res.pass2_governance.hard_red_flags:
        reasons.append(res.pass2_governance.hard_red_flags[0])
    if res.pass1_rubric.margin_cycle_crowding_flag:
        reasons.append("margin_cycle_crowding>300bps")
    if res.pass3_guidance.narrative_drift_detected:
        reasons.append("guidance_narrative_drift")
    if res.pass2_governance.rpt_cleanliness_score <= 2:
        reasons.append("weak_rpt_governance")
    if res.pass1_rubric.pricing_power_score <= 2:
        reasons.append("weak_pricing_power")
    if res.total_claims > 0 and res.verified_quotes_pct < 60.0:
        reasons.append(f"low_verified_quotes({res.verified_quotes_pct:.0f}%)")
    suffix = "; ".join(reasons[:3]) if reasons else "ranked_below_pass1_cutoff"
    return f"PASS1_CUTOFF(score={res.pass1_score:.1f}): {suffix}"


def prune_pass1_candidates(
    results: list[CompanyMultiPassResult],
    *,
    keep_count: int = 20,
) -> list[CompanyMultiPassResult]:
    eligible: list[CompanyMultiPassResult] = []
    hard_killed: dict[str, CompanyMultiPassResult] = {}

    for res in results:
        if res.pass4_bear_case.kill_switch_triggered or not res.pass2_governance.auditor_caro_clean:
            hard_killed[res.ticker] = res.model_copy(
                update={
                    "passed_pass1": False,
                    "rejection_reason": _summarize_rejection_reason(res),
                }
            )
        else:
            eligible.append(res)

    eligible.sort(key=lambda r: (-r.pass1_score, -r.verified_quotes_pct, r.anon_id))
    updated: list[CompanyMultiPassResult] = []
    for idx, res in enumerate(eligible):
        if idx < keep_count:
            updated.append(res.model_copy(update={"passed_pass1": True, "rejection_reason": ""}))
        else:
            updated.append(
                res.model_copy(
                    update={
                        "passed_pass1": False,
                        "rejection_reason": _summarize_rejection_reason(res),
                    }
                )
            )
    updated.extend(hard_killed.values())
    updated.sort(key=lambda r: (0 if r.passed_pass1 else 1, -r.pass1_score, r.anon_id))
    return updated


def benchmark_mlx_kv_cache(
    cfg: QualitativeConfig,
    *,
    target_tokens: int = 30000,
    backend: LLMBackend | None = None,
) -> MLXBenchmarkResult:
    active_backend = backend or MLXLocalLLMBackend(cfg.mlx_model)
    sentence = (
        "COMPANY_01 maintained gross margins across domestic branded products while expanding "
        "capacity on schedule with disciplined working capital management and clean arm's length "
        "related party disclosures approved by the Audit Committee. "
    )
    repeats = max(50, target_tokens // 30)
    synthetic_dossier = (
        "[DOC: VERIFIED_FACT_SHEET | READ_ONLY_JSON]\n"
        '```json\n{"entity_id": "COMPANY_01", "sector": "Capital Goods"}\n```\n\n'
        "[DOC: Q2 FY27 Concall | SECTION: Q&A]\n" + (sentence * repeats)
    )

    t0 = time.perf_counter()
    cache = active_backend.prepare_prefix_cache(synthetic_dossier)
    try:
        prefill_elapsed = float(
            cache.get("prefill_seconds", time.perf_counter() - t0)
            if isinstance(cache, dict)
            else (time.perf_counter() - t0)
        )
        prompt_tokens = int(
            cache.get("prompt_tokens", target_tokens) if isinstance(cache, dict) else target_tokens
        )
        prefill_tps = round(prompt_tokens / max(prefill_elapsed, 1e-6), 2)

        prompts = (
            ("pass1_moat_biz", load_prompt_template(cfg.prompts_dir, "pass1_moat_biz.txt")),
            ("pass2_governance", load_prompt_template(cfg.prompts_dir, "pass2_governance.txt")),
            (
                "pass3_guidance_audit",
                load_prompt_template(cfg.prompts_dir, "pass3_guidance_audit.txt"),
            ),
            ("pass4_bear_case", load_prompt_template(cfg.prompts_dir, "pass4_bear_case.txt")),
        )
        timings: list[PassTelemetry] = []
        for name, prompt in prompts:
            _, meta = active_backend.generate(
                prompt,
                prefix_cache=cache,
                max_tokens=min(512, cfg.mlx_max_tokens),
                temperature=0.0,
            )
            timings.append(PassTelemetry(pass_name=name, **meta))
    finally:
        release_fn = getattr(active_backend, "release_prefix_cache", None)
        if callable(release_fn):
            release_fn(cache)

    peak_mem_gb: float | None = None
    try:
        import mlx.core as mx

        if hasattr(mx, "get_peak_memory"):
            peak_mem_gb = round(float(mx.get_peak_memory()) / (1024**3), 3)
        elif hasattr(mx, "metal") and hasattr(mx.metal, "get_peak_memory"):
            peak_mem_gb = round(float(mx.metal.get_peak_memory()) / (1024**3), 3)
    except ImportError:
        pass

    avg_pass = round(sum(t.elapsed_seconds for t in timings) / len(timings), 4) if timings else 0.0
    reused = sum(1 for t in timings if t.cache_reused)
    return MLXBenchmarkResult(
        model_id=active_backend.model_id,
        dossier_tokens=prompt_tokens,
        prefill_seconds=round(prefill_elapsed, 4),
        prefill_tokens_per_sec=prefill_tps,
        pass_timings=timings,
        avg_pass_seconds=avg_pass,
        cache_reused_passes=reused,
        peak_memory_gb=peak_mem_gb,
    )
