# TruCare

Voice-first clinical capture for Indian clinics. A doctor records a
consultation, the raw audio is kept, the transcript is hash-chained, and the
signed record can be verified later for an insurance claim.

Live transcription is voice-only through **Wispr Flow** into the locked-keyboard
dictation box, and draft summaries run on a built-in local
rule-based clinical analyzer by default. To enable AI-generated clinical
summaries with **Google Gemini**, optionally set `GEMINI_API_KEY` (see
`.env.example`) — if unset or unavailable, TruCare falls back to the local
analyzer automatically.

## Run

```bash
docker compose up --build
```

Open <http://localhost:3000>. The SQLite database and raw audio live in the
`consulttrail-data` Docker volume mounted at `/data`.

### Without Docker

```bash
python -m venv .venv
./.venv/Scripts/python -m pip install -r requirements.txt   # Windows
# source .venv/bin/activate && pip install -r requirements.txt   # macOS/Linux
DATA_DIR=./data ./.venv/Scripts/python -m uvicorn app.main:app --host 127.0.0.1 --port 3000
```

`DATA_DIR` defaults to `/data`; without a writable `/data` the app falls back
to `./data` and prints nothing secret.

## Who uses it

A single doctor. There is no login and no multi-tenant access control. This is
a prototype, not a production clinical system. Do not put real patient data in
it.

## Flow

1. **Start consultation** — optional file number plus patient name. Entering a
   matching file number links the visit to that patient's earlier history; a new
   or blank file number creates a separate patient record. The portal is
   configured for a single doctor (`Dr. Isaac`). The record itself is created on
   the server when the visit first produces content (the first audio chunk or
   transcript line), so an empty session never appears in the consultation list.
2. **Live consultation** — press record. `MediaRecorder` buffers the audio in
   memory and uploads the complete clip to `POST /api/consultations/{id}/audio?part={n}`
   when recording stops, storing each start/stop clip intact without broken WebM
   headers. The dictation box stays focused during live consultation so **Wispr
   Flow** voice dictation auto-submits into the hash-chained transcript after a
   short pause. Manual keyboard typing is blocked during recording so the raw
   transcript reflects spoken consultation only — doctors cannot type or
   fabricate conversation lines. **Exit** closes the visit: pending dictation is
   flushed, the recorder stops, and the record moves to review.
3. **End and lock record** — hashes all retained audio clips, locks the raw
   transcript, and generates a local draft summary extracting presenting
   reasons/symptoms, pertinent negatives, vitals, history, investigations,
   assessment, medications, and follow-up advice. Recording is optional: a visit
   can be ended with no transcript lines and summarized in review.
4. **Review** — the raw transcript is read-only. A correction note records why
   the transcription was wrong and, separately, what was actually said; edits go
   into a separate `reviewed_text` layer and the original is shown struck
   through. Previous visits appear automatically when the patient has prior
   consultations. The summary is one editable block with evidence segment
   numbers (auto-saved if modified before moving to sign); the draft is kept
   separately. Every change writes an audit row.
5. **Sign** — the doctor's name from the record is printed as the attesting
   doctor; enter your medical council registration number (`reg_no`) and check
   the attestation box. The seal is computed and the record is frozen.
6. **Signed record** — attestation details (`signer`, `reg_no`, `signed_at`),
   seal, record hash (audio + transcript + summary) with its check, chain status,
   insurance verification bundle (`GET /api/consultations/{id}/bundle`), and
   printable HTML report (`GET /api/consultations/{id}/report`).

## Integrity model

- **Segment chain.** With `h₀ = "GENESIS"`, each segment hash is
  `SHA256(hₙ₋₁ + seq + start_time + speaker + text)`, with `start_time`
  canonicalised to three decimals. `GET /api/consultations/{id}` recomputes the
  chain and reports `transcript chain: intact` or where it broke. Deleting or
  reordering a segment is detected as a sequence gap.
- **Audio hash.** Ending the consultation stores `SHA256` across all retained
  audio clips in order (the empty-file hash if no audio was captured).
- **Three record hashes.** Each finished record carries three component hashes:
  `audio_sha` (the retained audio file), `transcript_sha` (`SHA256` over every
  line's sequence, time, speaker, raw text and reviewed text) and `summary_sha`
  (`SHA256` of the canonical final summary JSON). `record_hash` is the single
  value over those three:
  `SHA256("TRUCARE-RECORD-v1" + "\n" + audio_sha + "\n" + transcript_sha + "\n" + summary_sha + "\n" + segment count)`.
  It is computed and stored when the record is signed; every load recomputes
  the three parts and the combined value and reports whether they still match
  what was signed, so a changed line, a changed summary or a swapped audio file
  shows up as a mismatch.
- **Access for verification.** The hashes appear on the signed screen, in the
  printable report and as JSON at
  `GET /api/consultations/{id}/integrity` (no login in this prototype), together
  with the chain result, the seal and the summary text. A third party can
  re-download the audio from `GET /api/consultations/{id}/audio`, hash it with
  `sha256sum` and compare it with `audio_sha`; the report shows every line hash
  so the transcript can be checked by hand.
- **Seal.**
  `SHA256(canonical_final_summary + "\n" + last_transcript_hash + "\n" + audio_sha + "\n" + SHA256(signer + "|" + reg_no) + "\n" + signer + "\n" + reg_no + "\n" + signed_at)`.
  The final summary is serialised with sorted keys and no whitespace.

## State machine

`RECORDING → IN_REVIEW → SIGNED`

The server enforces it. While recording, transcript edits return **409**;
correction notes are added in review, after recording and transcription,
before locking. In review, the raw text and hashes cannot change; only the
reviewed layer, notes and summary can. After signing every edit endpoint
returns **409** — later changes would need an addendum.

## API

| Method | Path | Purpose |
| --- | --- | --- |
| GET | `/api/status` | Dictation provider, languages and summary provider |
| GET | `/api/patients` | Patient identities with file numbers and visit counts |
| GET | `/api/consultations` | Consultation list with status and chain verification |
| POST | `/api/consultations` | Start (patient name, optional `file_no` / `patient_id`) |
| POST | `/api/consultations/{id}/patient` | Link an unsigned consultation to an existing patient |
| GET | `/api/consultations/{id}` | Record, segments, notes, audit, chain, history, draft, summary |
| POST | `/api/consultations/{id}/audio` | Store complete audio clip for session (`?part=1`, `audio/webm` body) |
| GET | `/api/consultations/{id}/audio` | Download retained audio clip (`?part=1`) |
| POST | `/api/consultations/{id}/segments` | Add a transcript line (recording only) |
| PUT | `/api/consultations/{id}/segments/{seq}` | Save reviewed text (review only) |
| POST | `/api/consultations/{id}/notes` | Correction note on a segment: `note` (why it was wrong) and `correction` (what was said) |
| POST | `/api/consultations/{id}/end` | Lock transcript, hash audio, draft summary |
| PUT | `/api/consultations/{id}/summary` | Save the final summary text `{"summary": "…"}` (review only) |
| POST | `/api/consultations/{id}/sign` | Record attestation (`signer`, `doctor_reg_no`), seal and freeze |
| GET | `/api/consultations/{id}/report` | Printable HTML report |
| GET | `/api/consultations/{id}/integrity` | The three hashes, combined record hash, seal and chain as JSON |
| GET | `/api/consultations/{id}/bundle` | Downloadable insurance verification JSON bundle (signed only) |

Errors use a `detail` string that the UI shows directly.

## Data

SQLite at `$DATA_DIR/consulttrail.db` with `patient`, `consult`, `seg`, `note`
and `audit` tables. Raw audio is stored at
`$DATA_DIR/audio/{id}_part{n}.{webm|ogg|m4a|mp3|wav}` (with legacy `{id}.*`
fallback). `seg` also carries a `confidence` column for providers that return
one.

## Layout

```
app/main.py      API, SQLite, state machine, hashing, report
app/stt.py       Language and dictation status settings
app/summary.py   Optional Gemini AI summary with local rule-based fallback
app/static/      index.html, styles.css, app.js (vanilla JS, no CDN)
```

## Notes and limitations

- Transcription is **voice-only via Wispr Flow** into the focused live
  dictation box; the server never sends audio to external transcription APIs. If Wispr Flow mishears a word,
  corrections are added only in Review with an audited reason while keeping the
  original raw transcript intact.
- Recorded audio is WebM/Opus in Chromium browsers. Each start/stop recording
  session is stored as a separate clip so chunks remain valid playable WebM.
- Signing uses doctor name + medical council registration number attestation
  rather than a drawn signature image or live DSC/Aadhaar provider.
- No login, addendum flow, or PDF export — the report is a printable HTML page.
