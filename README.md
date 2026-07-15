# DRAW2PART

Draw2Part is an auditable 2D-drawing-to-SolidWorks pipeline. It accepts PDF,
PNG/JPEG, DWG, DXF, and eDrawings uploads, extracts drawing intent with Claude,
uses OpenAI vision as an adversarial OCR-backed checker, resolves only extracted
numeric candidates, builds template-caged VBA, prevalidates the same build plan
with CadQuery, automates SolidWorks when a private COM session is safe, and
writes a severity-ranked engineering report.

PDF/DXF vector entities and bounded raster Hough-circle evidence are supplied
to both vision passes as untrusted corroboration, never as dimension authority.

The browser UI is a static, no-build application served by FastAPI. Three.js
r161 and its STL controls are vendored under `ui/vendor`; no CDN or Node runtime
is needed in production.

## Quick start on Windows

Python 3.11 or newer and a 64-bit installation are required. SolidWorks is only
required for S6; S0-S5 and provisional S7 verification work without it.

```powershell
py -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -e ".[dev,cad,windows]"
Copy-Item .env.example .env
```

Edit `.env` and set at least `ANTHROPIC_API_KEY` for a new extraction.
`OPENAI_API_KEY` enables the independent Codex vision review and is preferred
for advisory macro review. Until that key is configured, S4 uses the configured
Claude client for advisory macro assembly and package review. Model-authored VBA
is always discarded: only repository-owned, deterministically rendered template
bytes can ship after static and echo gates. Without either provider key,
canonical macro assembly still runs and advisory review is visibly skipped.
Without the Anthropic key, a run cannot create a new extraction; immutable local
extraction reuse remains available.

Start the application:

```powershell
draw2part
```

Then open <http://127.0.0.1:8000>. The equivalent command is:

```powershell
python -m server.app
```

For macOS/Linux, install `.[dev,cad]` instead. S6 becomes an explicit manual
macro handoff and the UI continues through CadQuery preview and provisional STL
verification.

## Optional native tools

- Tesseract OCR: install it and either put `tesseract` on `PATH` or set
  `TESSERACT_CMD`. Its absence is reported as an S2a skip, never hidden. Each
  OCR invocation is bounded by `OCR_TIMEOUT_SECONDS`, and
  `OCR_TOTAL_TIMEOUT_SECONDS`, `OCR_MAX_TOTAL_PIXELS`, `OCR_MAX_TOKENS`, and
  `OCR_MAX_DIMENSION_CROPS` bound aggregate work and review evidence.
- PDF rendering retains native positioned text before OCR, deduplicates capped
  DPI attempts, and rejects documents above `MAX_PDF_PAGES` (25 by default).
- ODA File Converter: needed for DWG conversion. Set `ODA_CONVERTER` to the
  executable. Native DXF needs no ODA installation.
- SolidWorks: needed for automatic `.SLDPRT` and final `.STL` output. The direct
  COM builder starts only a process it can prove it owns. If COM attaches to an
  existing user session, Draw2Part refuses to modify or close it and reports a
  manual/open-item state.
  Unattended compiled VBA is limited to an explicit self-contained `.swp` whose
  `SOLIDWORKS_MACRO_PROJECT_SHA256` and `SOLIDWORKS_MACRO_BUILD_PLAN_SHA256`
  match the file and recomputed active plan. Unattested binaries are manual-only.
- eDrawings: automatic conversion is Windows-only. When its control cannot be
  automated, the UI gives an inline instruction to export PDF from eDrawings.

## Pipeline contract

| Stage | Owner | Result |
|---|---|---|
| S0 | deterministic | verbatim input workspace, adaptive normalized renders, vector metadata |
| S1 | Claude vision | strict extraction JSON; immutable canonical plus request-keyed versions |
| S2a | Tesseract | sparse OCR tokens over sheets and dimension crops |
| S2b | OpenAI vision | discrepancy-only findings; it cannot amend dimensions |
| S2c | Claude | bounded confirm/amend/unresolved arbitration with separate audit log |
| S3 | deterministic | canonical-inch resolution, dispositions, fixed seven-stage build order |
| S4 | OpenAI/Claude advisory + hard gates | advisory review; canonical VBA, exact echo, static audit |
| S5 | CadQuery/trimesh | provenance-bound watertight preview; blocks unsafe S6 builds |
| S6 | SolidWorks COM | named features, `.SLDPRT`, `.STL`, per-feature outcomes |
| S7 | trimesh + deterministic report | dimensional/topology checks and read-first engineering review |

Claude is the only model allowed to assert or amend drawing values. Codex is the
independent drawing checker; OpenAI or Claude may review S4, but neither provider's
VBA is executed. The resolver never invents a dimension: every
committed number must round-trip to an extracted candidate. The only drawing
hard failure is the absence of a closed outer profile. Unsupported or
under-specified CAD geometry is never silently logged as built: macro or S5
gates stop the final build and name the feature.
S4 makes at most `MACRO_ADVISORY_MAX_CALLS` provider requests per run (five by
default), reserving one for package-level review; deterministic gates still run
when that optional review budget is exhausted or a provider circuit opens.

Current automatic SolidWorks support covers rectangular/profile bases,
circular and rectangular/profile bosses on the base top face, plain through and
blind holes, rectangular/profile cuts and edge notches, and straight slots.
Straight closed polygon profiles are emitted edge-for-edge; open, curved,
self-intersecting, unit-ambiguous, or oversized profiles are hard-gated rather
than repaired or approximated. Blind-cut, slot, notch, and boss depth semantics
are shared across the build plan, macro package, CadQuery, and direct COM path.
Counterbores, countersinks, modeled threads, standalone pattern features,
fillet/chamfer edge selection, and features on non-base faces are preserved in
the plan but intentionally hard-gated until their feature-specific SolidWorks
selection data is explicit. CadQuery already models common counterbore and
countersink geometry for prevalidation; that preview is not misrepresented as
a finalized SolidWorks part.

Every run carries one correlation ID through the API, SSE, provider cost rows,
pipeline state, reports, and artifacts. Mutating uploads, conversions, display
names, or must-meet text is rejected while that part is running. Prior CAD files
are preserved under `_stale_cad_artifacts/`; the UI shows only a hash-bound
current S5 preview or an S7-verified final STL. Unitless STL coordinates are
checked against the committed envelope and converted only from a known unit
scale (inch/mm/cm/m/ft); arbitrary scale mismatches fail verification.

## Part workspace and outputs

Uploading creates the part folder immediately:

```text
parts/<Part>/
  input/                  original uploaded bytes
  renders/                normalized sheets and detected-view crops
  must_meet_spec.txt      optional user constraints
  output/
```

The output folder includes, as stages become available:

```text
<Part>.SLDPRT
<Part>.STL
prevalidation.stl
<Part>_extraction.json
<Part>_extraction_amended.json
extractions/                         request-keyed immutable S1 versions
ocr_tokens.json
review_findings.json
arbitration_log.json
<Part>_resolved.json
<Part>_build_plan.json
<Part>_dispositions.json
macros/
<Part>_macros.zip
codex_macro_review.json
<Part>_audit_report.json
prevalidation_report.json
<Part>_model_check.txt
<Part>_feature_verification.json
<Part>_engineering_review.txt
<Part>_learning_loop.txt
run_history/                         run-ID-keyed learning reports
cad_artifact_provenance.json
_stale_cad_artifacts/                preserved prior-run CAD outputs
usage_log.txt
pipeline_state.json
```

Input, spec, prompt, model, evidence, and schema identities are tied to S1.
`reuse_extraction=true` explicitly selects the canonical raw artifact and
rejects an input-hash mismatch or missing trustworthy binding. The one-time
`allow_unbound_extraction_reuse=true` override is required to bind a legacy raw
artifact whose input identity cannot otherwise be proven. With reuse disabled, a changed request selects
or creates a new immutable version without overwriting the canonical file.
Single-sheet logical-view regions are remapped into crop coordinates for
OCR/Codex and mapped back to the source-sheet frame for persisted UI findings.

## API

The UI uses these principal endpoints:

```text
POST /api/upload
POST /api/convert-dwg
POST /api/convert-edrw
POST /api/run
GET  /api/progress?run_id=<id>
GET  /api/runs/<id>
GET  /api/parts
GET  /api/parts/<id>/summary
GET  /api/parts/<id>/review
GET  /api/parts/<id>/artifact/<name>
GET  /api/parts/<id>/spec
POST /api/parts/<id>/spec
GET  /api/config
GET  /api/health
```

`POST /api/run` accepts one part or all parts and the options `commit_mode`,
`strict_gate`, `arbitration_rounds`, `reuse_extraction`,
`allow_unbound_extraction_reuse`, and `enable_solidworks_build`. Progress is sent as
Server-Sent Events with S0-S7 status, elapsed time, substage detail, and cost.

## Verification

```powershell
python -m pytest -q
python -m ruff check pipeline server tests
python -m compileall -q pipeline server tests
node --check ui/app.js
```

Provider calls are isolated behind injectable clients, and SolidWorks is
isolated behind injectable COM objects. The test suite therefore exercises the
contracts, deterministic resolver, macro safety gates, orchestration, API, and
verified COM call arities without spending API credits or touching a user CAD
session.
