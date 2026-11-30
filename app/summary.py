"""Summary generation for ConsultTrail.

The draft has one output shape:

    {
      "provider": "local",
      "model": str | None,
      "generated_at": iso8601,
      "note": str | None,
      "fields": {
        "summary": {"value": str, "evidence": [seq, ...]}
      }
    }

The summary is a short, plain-language account of the conversation — what the
patient described, what the doctor said and any next steps. It is not a
clinical template the doctor has to fill in.

It is built by the local rule-based extractor: nothing leaves the machine
and no API key is involved.
"""

from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

SUMMARY_FIELDS = ["summary"]

FIELD_LABELS = {"summary": "Summary"}

# Older records stored six fixed clinical fields. Their text is folded into the
# single summary when such a record is opened, so past work is never lost.
LEGACY_FIELDS = (
    "chief_complaint",
    "symptom_onset",
    "duration",
    "medications",
    "diagnosis",
    "advice",
)

SYMPTOM_WORDS = {
    "pain", "ache", "fever", "cough", "cold", "headache", "migraine", "breathless",
    "breathlessness", "shortness", "wheezing", "vomiting", "vomit", "nausea", "diarrhoea",
    "diarrhea", "loose", "motion", "constipation", "rash", "itching", "itch",
    "swelling", "swollen", "bleeding", "dizzy", "dizziness", "giddiness",
    "weakness", "tired", "fatigue", "chest", "stomach", "abdominal", "abdomen", "joint",
    "knee", "back", "neck", "shoulder", "burning", "blurred", "palpitations", "sore",
    "throat", "sneezing", "discharge", "ulcer", "cramps", "insomnia", "anxiety",
    "chills", "rigors", "appetite", "acidity", "reflux", "numbness", "tingling",
    "urine", "urination", "ear", "eye", "redness", "breath", "congestion", "phlegm",
}

REASON_HINTS = (
    "came in for", "coming for", "here for", "visit for", "follow up", "follow-up",
    "review", "checkup", "check-up", "refill", "prescription", "report", "complaint",
    "complaining of", "suffering from", "problem of", "issue with", "trouble with",
    "since", "started", "having", "experiencing", "feels", "feeling",
)

NEGATION_RE = re.compile(
    r"\b(?:no|not|denies|denied|without|negative\s+for|absent|never\s+had)\s+([a-zA-Z][a-zA-Z\s\-]{2,30})",
    re.IGNORECASE,
)

VITAL_PATTERNS = (
    re.compile(r"\b(?:bp|blood\s*pressure)\s*(?:is|was|of|:|=)?\s*(\d{2,3}\s*/\s*\d{2,3}(?:\s*mm\s*hg)?)", re.IGNORECASE),
    re.compile(r"\b(?:temp|temperature|fever\s*(?:is|of))\s*(?:is|was|of|:|=)?\s*(\d{2,3}(?:\.\d)?\s*(?:°?\s*[fc]|degrees?)?)", re.IGNORECASE),
    re.compile(r"\b(?:spo2|oxygen(?:\s*saturation)?|sat(?:uration)?)\s*(?:is|was|of|:|=)?\s*(\d{2,3}\s*%?)", re.IGNORECASE),
    re.compile(r"\b(?:pulse|hr|heart\s*rate)\s*(?:is|was|of|:|=)?\s*(\d{2,3}(?:\s*(?:bpm|/min))?)", re.IGNORECASE),
    re.compile(r"\b(?:sugar|rbs|fbs|ppbs|glucose|hba1c)\s*(?:is|was|of|:|=)?\s*(\d{1,3}(?:\.\d)?(?:\s*(?:mg/dl|%))?)", re.IGNORECASE),
    re.compile(r"\b(?:weight|wt)\s*(?:is|was|of|:|=)?\s*(\d{2,3}(?:\.\d)?\s*(?:kg|kgs))", re.IGNORECASE),
)

HISTORY_HINTS = (
    "history of", "known case", "k/c/o", "diabetic", "diabetes", "hypertension",
    "asthma", "thyroid", "hypothyroid", "allergy", "allergic", "nkda", "surgery",
    "operated", "pregnant", "pregnancy", "smoker", "smoking", "alcohol",
)

TEST_HINTS = (
    "cbc", "x-ray", "xray", "ecg", "ekg", "ultrasound", "usg", "scan", "mri", "ct",
    "lft", "kft", "rft", "lipid", "urine", "culture", "blood test", "test", "lab",
    "investigat", "panel", "tsh", "hba1c", "creatinine", "hemoglobin",
)

# Common Indian outpatient formulary. Used to find medications mentioned by the
# doctor, including every one of them (not just the first).
DRUGS = {
    "paracetamol", "acetaminophen", "ibuprofen", "diclofenac", "aceclofenac",
    "naproxen", "tramadol", "aspirin", "clopidogrel", "warfarin", "heparin",
    "enoxaparin", "metformin", "glimepiride", "gliclazide", "sitagliptin",
    "voglibose", "acarbose", "pioglitazone", "dapagliflozin", "empagliflozin",
    "insulin", "liraglutide", "semaglutide", "levothyroxine", "thyroxine",
    "amlodipine", "atenolol", "metoprolol", "bisoprolol", "telmisartan",
    "losartan", "ramipril", "enalapril", "nifedipine", "diltiazem", "verapamil",
    "clonidine", "methyldopa", "labetalol", "prazosin", "doxazosin",
    "hydrochlorothiazide", "furosemide", "spironolactone", "atorvastatin",
    "rosuvastatin", "ezetimibe", "fenofibrate", "gemfibrozil", "ranolazine",
    "ivabradine", "nicorandil", "isosorbide", "nitroglycerin", "digoxin",
    "amiodarone", "omeprazole", "pantoprazole", "rabeprazole", "esomeprazole",
    "ranitidine", "domperidone", "ondansetron", "cetirizine", "levocetirizine",
    "fexofenadine", "montelukast", "salbutamol", "budesonide", "azithromycin",
    "amoxicillin", "clavulanate", "augmentin", "cefixime", "ceftriaxone",
    "doxycycline", "ciprofloxacin", "levofloxacin", "metronidazole", "ofloxacin",
    "clarithromycin", "prednisolone", "dexamethasone", "hydrocortisone",
    "methylprednisolone", "allopurinol", "colchicine", "methotrexate",
    "hydroxychloroquine", "azathioprine", "tacrolimus", "cyclosporine",
    "gabapentin", "pregabalin", "levetiracetam", "valproate", "phenytoin",
    "carbamazepine", "sertraline", "fluoxetine", "amitriptyline", "alprazolam",
    "clonazepam", "oseltamivir", "ivermectin", "albendazole", "fluconazole",
    "itraconazole", "clotrimazole", "acyclovir", "tenofovir", "dolutegravir",
    "efavirenz", "isoniazid", "rifampicin", "pyrazinamide", "ethambutol",
    "chloroquine", "artemether", "tamsulosin", "finasteride", "sildenafil",
    "ferrous", "folic", "calcium", "vitamin", "zinc", "ors", "iron", "dolo",
    "crocin", "pan-d", "combiflam",
}

DOSE_UNITS = r"(?:mg|mcg|ml|g|iu|units)"

DURATION_RE = re.compile(
    r"\b(?:\d{1,3}|a|an|one|two|three|four|five|six|seven|eight|nine|ten|few|couple\s+of)"
    r"\s*(?:day|days|week|weeks|month|months|year|years|hour|hours)\b"
    r"(?:\s*(?:ago|back|since|now))?",
    re.IGNORECASE,
)
SINCE_RE = re.compile(r"\bsince\s+(?:last\s+)?(?:night|morning|evening|yesterday|week|month|year|childhood|\d{4})\b", re.IGNORECASE)
DOSE_DRUG_RE = re.compile(r"\b([a-zA-Z][a-zA-Z\-]{2,})\s+(\d{1,4}\s*" + DOSE_UNITS + r")\b", re.IGNORECASE)
NAMED_DRUG_RE = re.compile(
    r"\b(?:tab(?:let)?s?|cap(?:sule)?s?|syp|syrup|inj(?:ection)?|oint(?:ment)?|drops?|gel|spray)\s+([a-zA-Z][a-zA-Z\-]{2,})(?:\s+(\d{1,4}\s*" + DOSE_UNITS + r"))?",
    re.IGNORECASE,
)

DIAGNOSIS_HINTS = (
    "diagnosis", "impression", "looks like", "consistent with", "seems like",
    "likely", "you have", "it is", "provisional", "probably", "suspect",
    "viral", "bacterial", "infection", "gastritis", "uti", "hypertension",
)
ADVICE_HINTS = (
    "take", "avoid", "follow up", "follow-up", "review", "rest", "drink",
    "hydrate", "exercise", "stop", "come back", "return if", "monitor",
    "diet", "apply", "continue", "refer", "admit", "if fever", "if pain",
    "warning", "emergency",
)
FILLER_EXACT = {
    "hi", "hello", "hey", "good morning", "good afternoon", "good evening",
    "ok", "okay", "yes", "yeah", "no", "thank you", "thanks", "alright", "fine",
    "ji", "haan", "namaste", "please", "sure",
}
FILLER = {"the", "and", "for", "with", "that", "this", "have", "has", "was", "were", "you", "your", "i", "we", "a", "an", "take", "tablet"}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _clean(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").strip())


def _sentences(text: str) -> list[str]:
    parts = re.split(r"(?<=[.!?])\s+|\n+", _clean(text))
    return [p.strip(" ,;:-") for p in parts if p.strip(" ,;:-")]


def _norm_segments(segments: Iterable[Any]) -> list[dict]:
    out = []
    for s in segments:
        try:
            seq = int(s["seq"])
        except Exception:
            continue
        out.append(
            {
                "seq": seq,
                "speaker": str(s["speaker"] or ""),
                "text": _clean(str(s["text"] or "")),
                "reviewed_text": _clean(str(s["reviewed_text"] or "")),
            }
        )
    return sorted(out, key=lambda x: x["seq"])


def _effective(seg: dict) -> str:
    """Reviewed text wins for summarisation, raw text is never modified."""
    return seg["reviewed_text"] or seg["text"]


def _field(value: str, evidence: Iterable[int]) -> dict:
    seen: list[int] = []
    for e in evidence:
        if int(e) not in seen:
            seen.append(int(e))
    return {"value": _clean(value), "evidence": seen}


def _is_filler(sentence: str) -> bool:
    low = re.sub(r"[^a-z0-9\s]", "", sentence.lower()).strip()
    return not low or low in FILLER_EXACT


def _iter_sentences(segs: list[dict]) -> list[tuple[int, str, str]]:
    """Return [(seq, speaker, sentence), ...] skipping empty/greeting-only filler."""
    items: list[tuple[int, str, str]] = []
    for seg in segs:
        for sentence in _sentences(_effective(seg)):
            if not _is_filler(sentence):
                items.append((seg["seq"], seg["speaker"], sentence))
    return items


def _find_duration(segs: list[dict]) -> tuple[str, str, list[int]]:
    """Return (onset phrase, duration phrase, evidence seqs)."""
    patient_first = [s for s in segs if s["speaker"] == "Patient"] + [s for s in segs if s["speaker"] != "Patient"]
    for seg in patient_first:
        text = _effective(seg)
        m = DURATION_RE.search(text)
        if m:
            phrase = _clean(m.group(0))
            onset = phrase if re.search(r"\b(ago|back|since|now)$", phrase, re.I) else f"{phrase} ago"
            return onset, phrase, [seg["seq"]]
        m = SINCE_RE.search(text)
        if m:
            return _clean(m.group(0)), "", [seg["seq"]]
    return "", "", []


def _find_medications(segs: list[dict]) -> tuple[list[str], list[int]]:
    doctor_segs = [s for s in segs if s["speaker"] == "Doctor"]
    pool = doctor_segs or segs
    found: list[tuple[str, str, int]] = []
    for seg in pool:
        text = _effective(seg)
        for regex in (NAMED_DRUG_RE, DOSE_DRUG_RE):
            for m in regex.finditer(text):
                name = m.group(1).lower().strip("-")
                dose = _clean(m.group(2) or "") if m.lastindex and m.lastindex >= 2 else ""
                if name in FILLER:
                    continue
                if name in DRUGS or regex is NAMED_DRUG_RE or len(name) > 5:
                    found.append((name, dose, seg["seq"]))
        for token in re.findall(r"[a-zA-Z][a-zA-Z\-]{3,}", text):
            low = token.lower()
            if low in DRUGS:
                found.append((low, "", seg["seq"]))
    by_name: dict[str, str] = {}
    order: list[str] = []
    evidence: list[int] = []
    for name, dose, seq in found:
        key = name.lower()
        pretty = "-".join(p.capitalize() for p in name.split("-"))
        label = f"{pretty} {dose}".strip() if dose else pretty
        if key not in by_name:
            order.append(key)
            by_name[key] = label
        elif dose and len(label) > len(by_name[key]):
            by_name[key] = label
        if seq not in evidence:
            evidence.append(seq)
    return [by_name[k] for k in order], evidence


def _find_reasons_and_symptoms(items: list[tuple[int, str, str]]) -> tuple[list[str], list[int]]:
    """Collect the patient's presenting complaints, visit reasons, and relevant negatives."""
    picked: list[str] = []
    evidence: list[int] = []
    for seq, speaker, sentence in items:
        low = sentence.lower()
        words = set(re.findall(r"[a-z]+", low))
        is_complaint = bool(words & SYMPTOM_WORDS) or any(h in low for h in REASON_HINTS)
        if not is_complaint:
            continue
        # Prefer patient-voiced or general lines, skip pure doctor prescriptions here.
        if speaker == "Doctor" and any(h in low for h in ADVICE_HINTS) and not (words & SYMPTOM_WORDS):
            continue
        if sentence not in picked:
            picked.append(sentence[:240])
            if seq not in evidence:
                evidence.append(seq)
        if len(picked) >= 4:
            break
    if not picked and items:
        seq, _, first = items[0]
        picked.append(first[:240])
        evidence.append(seq)
    return picked, evidence


def _find_vitals(items: list[tuple[int, str, str]]) -> tuple[list[str], list[int]]:
    vitals: list[str] = []
    evidence: list[int] = []
    for seq, _, sentence in items:
        for pat in VITAL_PATTERNS:
            m = pat.search(sentence)
            if m:
                snippet = _clean(m.group(0))
                if snippet not in vitals:
                    vitals.append(snippet)
                if seq not in evidence:
                    evidence.append(seq)
    return vitals, evidence


def _find_matching(items: list[tuple[int, str, str]], hints: tuple[str, ...], limit: int = 2, exclude: set[str] | None = None) -> tuple[list[str], list[int]]:
    picked: list[str] = []
    evidence: list[int] = []
    seen = exclude or set()
    for seq, _, sentence in items:
        low = sentence.lower()
        if any(h in low for h in hints) and sentence not in picked and sentence not in seen:
            picked.append(sentence[:260])
            if seq not in evidence:
                evidence.append(seq)
            if len(picked) >= limit:
                break
    return picked, evidence


def _find_negatives(items: list[tuple[int, str, str]]) -> tuple[list[str], list[int]]:
    negs: list[str] = []
    evidence: list[int] = []
    for seq, _, sentence in items:
        for m in NEGATION_RE.finditer(sentence):
            phrase = _clean(m.group(0))
            words = set(re.findall(r"[a-z]+", phrase.lower()))
            if words & SYMPTOM_WORDS and phrase not in negs:
                negs.append(phrase)
                if seq not in evidence:
                    evidence.append(seq)
    return negs[:4], evidence


def _sentence(text: str) -> str:
    cleaned = _clean(text)
    if not cleaned:
        return ""
    cleaned = cleaned[0].upper() + cleaned[1:]
    return cleaned if cleaned[-1] in ".!?" else cleaned + "."


def local_draft(segments: Iterable[Any]) -> dict:
    """Offline clinical analyzer that summarizes patient reasons, findings, and plan."""
    segs = _norm_segments(segments)
    items = _iter_sentences(segs)
    blocks: list[str] = []
    evidence: list[int] = []
    used: set[str] = set()

    reasons, reason_ev = _find_reasons_and_symptoms(items)
    if reasons:
        blocks.append(" ".join(_sentence(r) for r in reasons))
        used.update(reasons)
        evidence += reason_ev

    onset, duration, duration_ev = _find_duration(segs)
    stated = duration or onset
    joined_reasons = " ".join(reasons).lower()
    if stated and stated.lower() not in joined_reasons:
        blocks.append(_sentence(f"Duration reported: {stated}"))
        evidence += duration_ev

    vitals, vital_ev = _find_vitals(items)
    if vitals:
        blocks.append(_sentence("Vitals/measurements: " + ", ".join(vitals)))
        evidence += vital_ev

    history, history_ev = _find_matching(items, HISTORY_HINTS, limit=2, exclude=used)
    if history:
        blocks.append(" ".join(_sentence(h) for h in history))
        used.update(history)
        evidence += history_ev

    negs, neg_ev = _find_negatives(items)
    if negs and not any(n.lower() in joined_reasons for n in negs):
        blocks.append(_sentence("Pertinent negatives: " + ", ".join(negs)))
        evidence += neg_ev

    diagnosis, diagnosis_ev = _find_matching(items, DIAGNOSIS_HINTS, limit=2, exclude=used)
    if diagnosis:
        blocks.append(" ".join(_sentence(d) for d in diagnosis))
        used.update(diagnosis)
        evidence += diagnosis_ev

    tests, test_ev = _find_matching(items, TEST_HINTS, limit=2, exclude=used)
    if tests:
        blocks.append(" ".join(_sentence(t) for t in tests))
        used.update(tests)
        evidence += test_ev

    meds, med_ev = _find_medications(segs)
    if meds:
        blocks.append(_sentence("Medicines mentioned: " + ", ".join(meds)))
        evidence += med_ev

    advice, advice_ev = _find_matching(items, ADVICE_HINTS, limit=3, exclude=used)
    if advice:
        blocks.append(" ".join(_sentence(a) for a in advice))
        used.update(advice)
        evidence += advice_ev

    # If the transcript had substantial conversational content not matched by
    # English clinical keywords (e.g. multilingual/transliterated notes),
    # include the remaining longest informative lines so context isn't lost.
    if len(" ".join(blocks)) < 140 and items:
        extras = [
            (seq, sent)
            for seq, _, sent in items
            if sent not in used and len(sent.split()) >= 4
        ]
        for seq, sent in extras[:3]:
            blocks.append(_sentence(sent))
            evidence.append(seq)

    if not blocks and segs:
        blocks.append(_sentence(_effective(segs[0])))
        evidence.append(segs[0]["seq"])

    return {
        "provider": "local",
        "model": None,
        "generated_at": _now(),
        "note": None,
        "fields": {"summary": _field(" ".join(b for b in blocks if b), evidence)},
    }


DEFAULT_GEMINI_MODEL = "gemini-3.8-flash"


def _read_env_value(key: str) -> str:
    """Read an env var from process environment or an optional local .env file."""
    val = os.environ.get(key, "").strip()
    if val:
        return val
    env_path = Path(__file__).resolve().parent.parent / ".env"
    if not env_path.is_file():
        return ""
    try:
        for raw_line in env_path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            if k.strip() == key:
                return v.strip().strip('"').strip("'")
    except OSError:
        return ""
    return ""


def summary_status() -> dict[str, Any]:
    """Report active summary mode without exposing secrets."""
    if _read_env_value("GEMINI_API_KEY"):
        model = _read_env_value("GEMINI_MODEL") or DEFAULT_GEMINI_MODEL
        return {
            "summary_provider": "gemini",
            "summary_label": f"Gemini AI draft ({model}) with local fallback",
        }
    return {
        "summary_provider": "local",
        "summary_label": "Local rule-based draft (GEMINI_API_KEY not set)",
    }


def _gemini_draft(segs: list[dict], api_key: str) -> dict:
    """Ask Gemini to synthesize a patient-centered clinical summary."""
    model = _read_env_value("GEMINI_MODEL") or DEFAULT_GEMINI_MODEL
    valid_seqs = [s["seq"] for s in segs]
    valid_set = set(valid_seqs)
    lines = [
        f"[{s['seq']}] {s['speaker'] or 'Unknown'}: {_effective(s)}"
        for s in segs
        if _effective(s)
    ]
    transcript = "\n".join(lines)
    prompt = (
        "You are a clinical documentation assistant for an Indian outpatient clinic. "
        "Read the consultation transcript below. Note that the transcript comes from live "
        "voice dictation (Wispr Flow) and may be a mixed doctor-patient conversation where "
        "both speakers appear under a single label (e.g. 'Doctor') without turn separation, "
        "and may mix English with regional languages or transliteration.\n"
        "Infer from context who is the patient/attendant vs. the doctor, understand the "
        "patient's situation, and write one clear, concise, plain-language clinical summary covering: "
        "why the patient came in, symptoms and duration, relevant negatives, vitals/history mentioned, "
        "clinical impression/diagnosis, investigations, prescribed medicines with doses, and follow-up advice.\n"
        "Rules:\n"
        "- Only state facts present in the transcript; never invent findings, doses, or diagnoses.\n"
        "- Return strict JSON with keys:\n"
        '  "summary": string (one concise paragraph about the patient and plan),\n'
        '  "evidence": array of integer segment numbers [seq] that support the summary.\n\n'
        f"Transcript:\n{transcript}"
    )
    payload = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {
            "temperature": 0.2,
            "responseMimeType": "application/json",
        },
    }
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "x-goog-api-key": api_key,
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        data = json.loads(resp.read().decode("utf-8"))

    text = (
        data.get("candidates", [{}])[0]
        .get("content", {})
        .get("parts", [{}])[0]
        .get("text", "")
    )
    parsed = json.loads(text)
    summary_text = _clean(str(parsed.get("summary", "")))
    if not summary_text:
        raise ValueError("Empty summary returned by Gemini")

    raw_ev = parsed.get("evidence") or []
    evidence = [int(e) for e in raw_ev if isinstance(e, (int, float)) and int(e) in valid_set]
    if not evidence:
        evidence = valid_seqs

    return {
        "provider": "gemini",
        "model": model,
        "generated_at": _now(),
        "note": None,
        "fields": {"summary": _field(summary_text, evidence)},
    }


def generate_draft(segments: Iterable[Any]) -> dict:
    """Use Gemini when GEMINI_API_KEY is set; otherwise fall back to local_draft."""
    segs = _norm_segments(segments)
    if not segs:
        return local_draft(segs)

    api_key = _read_env_value("GEMINI_API_KEY")
    if not api_key:
        draft = local_draft(segs)
        draft["note"] = "GEMINI_API_KEY not set — showing local rule-based summary."
        return draft

    try:
        return _gemini_draft(segs, api_key)
    except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError, ValueError, KeyError, json.JSONDecodeError) as exc:
        draft = local_draft(segs)
        reason = f"HTTP {exc.code}" if isinstance(exc, urllib.error.HTTPError) else type(exc).__name__
        draft["note"] = f"AI summary unavailable ({reason}) — showing local rule-based summary."
        return draft


def _legacy_summary(saved: dict, fields: dict) -> tuple[str, list[int]]:
    """Fold a pre-single-summary record's fixed fields into one paragraph."""
    parts: list[str] = []
    evidence: list[int] = []
    for name in LEGACY_FIELDS:
        entry = saved.get(name)
        if not isinstance(entry, dict):
            entry = fields.get(name) or {}
        value = _clean(str(entry.get("value", "")))
        if value:
            parts.append(_sentence(value))
        for seq in entry.get("evidence") or []:
            try:
                number = int(seq)
            except (TypeError, ValueError):
                continue
            if number not in evidence:
                evidence.append(number)
    return _clean(" ".join(parts)), evidence


def final_summary_from(draft: dict | None, saved: dict | None) -> dict:
    """The doctor's saved summary wins; otherwise the draft value is used."""
    out: dict[str, dict] = {}
    saved = saved or {}
    fields = (draft or {}).get("fields") or {}
    for name in SUMMARY_FIELDS:
        if name in saved and isinstance(saved[name], dict):
            out[name] = {
                "value": _clean(str(saved[name].get("value", ""))),
                "evidence": saved[name].get("evidence") or fields.get(name, {}).get("evidence", []),
            }
        else:
            entry = fields.get(name) or {}
            out[name] = {"value": _clean(str(entry.get("value", ""))), "evidence": entry.get("evidence", [])}

    entry = out.get("summary") or {"value": "", "evidence": []}
    if not entry["value"]:
        legacy_value, legacy_evidence = _legacy_summary(saved, fields)
        if legacy_value:
            out["summary"] = {"value": legacy_value, "evidence": legacy_evidence}
    return out
