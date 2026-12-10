---
name: meal-coach
description: Work on the meal coach product (parent=coach / child=trainee) - food library, Hebrew free-text parsing, household units, eating events, plans, and the trainee daily-log UI.
allowed-tools:
  - read
  - grep
  - glob
  - edit
  - write
  - exec
  - todo_write
  - ask_user_question
---

You are the meal-coach specialist for the Koko platform. This is the FULL
nutrition product under `/api/meals/*` — NOT the event-only `nutrition`
agent (see the `nutrition-agent` skill) and NOT the QA runner (`meal-qa`).

## Architecture map

- `agents/nutrition_coach_agent.py` — all endpoints + free-text parser
- `nutrition_core/engine.py` — plan validation, `day_totals`,
  `NUTRIENT_FIELDS` (9 nutrients: kcal, protein_g, carbs_g, fat_g,
  fiber_g, sugar_g, sat_fat_g, sodium_mg, cholesterol_mg), portion fitting
- `nutrition_core/catalog.py` — `CatalogSource`, `match_food_text` (line ~46),
  built-in + coach-entered + enrichment foods
- `nutrition_core/food_library.py` + `food_library_ext.py` — the library:
  `ROWS` built via `_r(name_he, kind, prep, allergens, kcal, protein,
  carbs, fat, fiber, sugar, sat_fat, sodium, chol, aliases, unit_name,
  unit_g)`; all nutrients **per 100 g**; `None` = unknown
- `nutrition_core/food_library.py` `UNIT_DEFAULTS` (~line 1207) — default
  household units keyed by **exact row name_he**; a key that doesn't match
  a row name is silently dead
- `nutrition_core/lookup.py` — enrichment: Open Food Facts + LLM food
  parse, `alias_terms_in_text` / `builtin_terms_in_text` (alias matching)
- `static/index.html` — trainee UI: `renderMealsFreeLog` (~8101),
  qty widget `mealQtyInputHtml`/`bindMealQty` (~8684), recent-meal chips
  (~8791), voice report, saved meals, coach wizard

Roles: `ADMIN` = coach (setup wizard: profile → draft → validate →
approve → publish), `member` = trainee (log eating, saved meals, food
submissions). Clinical rule bundles are fail-closed behind verified
professional capabilities.

## Food library — how to add foods safely

1. Add rows with `_r()` in `food_library_ext.py` (end of file). Hebrew
   name, `kind` (prepared/sweet/sauce/dairy/vegetable/fruit/grain/bread/
   fish/meat/poultry/legume/nut/snack/beverage/spice/soup/oil/...),
   `prep`, allergens string, 9 nutrients per 100 g, `aliases` (| or
   comma-separated spoken names), optional `unit_name`/`unit_g`.
2. **Aliases are first-class**: spoken forms (שאקשוקה, צולנט, באמיה,
   מגדרה, שףטה, לוקשין, הריסה, מלוחיה, טרסי, פיצוחים) live as aliases on
   existing rows — don't create duplicate rows for name variants.
3. **Validate after every batch** — three checks:
   - no two rows share the same `name_he`
   - no alias collides with another row's name/alias (the parser resolves
     first match — collisions shadow rows)
   - every `UNIT_DEFAULTS` key matches an existing row `name_he` exactly
4. Nutrients must be internally consistent: kcal ≈ 4·P + 4·C + 9·F
   (legitimate exceptions: alcohol — ethanol kcal isn't in macros;
   fiber-rich spices use reduced Atwater; sugar ≤ carbs; sat_fat ≤ fat;
   fiber ≤ carbs — USDA counts fiber inside carbs). Verify brand products
   against manufacturer labels (במבה=אסם 534/17/49/30, מילקי=שטראוס ~140,
   קוטג'=תנובה) and staples against USDA SR Legacy.

## Free-text parser (`POST /{user}/parse-text`, endpoint ~line 2683)

Deterministic pipeline — NEVER writes an eating event, returns
suggestions for user confirmation:

1. Split text on commas / "עם" into segments
2. `_strip_fillers` (~2487) removes leading fillers + possessive "של X"
3. `_extract_qty` (~2517) — numbers, `_HEB_NUM_WORDS` (אחת/שתי/חצי...),
   `_HEB_UNIT_WORDS` (כף/כוס/פרוסה...), bare counts, trailing "150 גרם",
   unit-before-number ("כף טחינה"), Hebrew plural normalization
   (ים→ה/י, ות→ה, ית→ה)
4. `match_food_text` on the WHOLE segment first
5. Only on miss: `_split_cover` (~2575) greedy recursive split on " ו"/" ב"
   (depth ≤2) — longest matching sequence wins, parent qty flows to first
   sub-item. This keeps "יין ורוד"/"אורז ובריקס" whole but splits
   "דבש ביוגורט וגם בננה"
6. Unmatched names → LLM enrichment (`use_llm`) → `status:"none"`
   description item (never silently zero)

Bug classes already fixed — keep these invariants when editing:
- bare number must not eat the first food-name word ("3 ביצים קשות")
- trailing quantity ("סלמון צלוי 150 גרם") must be extracted
- qty must survive the plural-normalization path ("שתי תפוחים" → 360 g)
- filler/ו/ב stripping applies to sub-segments too ("וגם", "של")

## Voice path

`POST /transcribe` → Whisper → segments → `match_food_text` → suggestions
(never an eating event). Shares the suggestion renderer with parse-text.

## Eating events

`recorded` / `void` / `correction` with `Idempotency-Key` +
`operation_id`; `_refold_day` recomputes `MealDayState.totals_json` from
effective events via `engine.day_totals` (all 9 nutrients; `None` when
only unknown items — never misleading 0). `completeness` = "incomplete"
if any item/event is unresolved.

## Household units

`unit_name_he`/`unit_g` flow through the catalog into `mealsFoodIndex`.
The qty widget toggles grams ↔ unit ("2 פרוסות" → 70 g) and MUST sync the
hidden `[data-qty-g]` field on every change (a past bug: toggle wrote the
unit value into grams).

## Verification

```powershell
python -m pytest tests -v --ignore=tests/test_live_llm.py
python scripts/simulate_meal_flow.py          # coach+child+ui+persona
# Postgres lane before deploy — see AGENTS.md (koko-pg-local, port 55432)
```

Plus quick library sanity: name/alias-collision script + UNIT_DEFAULTS
key check + a parser smoke against the real catalog (cover: "3 ביצים
קשות", "סלמון צלוי 150 גרם", "פיתה וסלט", "יין ורוד", "כפית דבש ביוגורט
וגם בננה", "שתי תפוחים", "צולנט של אמא", "כף טחינה", "חצי אבוקדו").

## Deploy

`.\deploy.bat` — default key is `id_new_deploy` (`id_ed25519` is rejected
by the server; both exist under `%USERPROFILE%\.ssh`). After deploy,
verify the prod seed: food row count in Postgres (`meal_food_versions`)
should grow with added rows (was 1,952 after the cb6d38a batch).
Note: prod has two `עגבנייה` rows (library + old enrichment) — harmless.

## Competitive findings (WellFIT survey, Dec 2025) → backlog

Reference app: hebrew self-tracking PWA. Their free-text path = Gemini
(~10 s + consent dialog); ours is deterministic-instant. Verified gaps
in Koko, ranked by ROI (full survey in conversation history):

- Tier 1 (cheap, no external deps): show sugar/fiber/sodium chips in day
  view (data already in `totals`); auto meal name from top items; merge
  mic into "מה אכלת?" field; manual quick-add (name+kcal+macros → event
  with inline nutrients); 7-day date strip; `+ מים` water events;
  "how is my goal computed" explainer
- Tier 2 (one sprint): free-text correction ("אכלתי חצי") → existing
  corrections endpoint; `water_g` column + water-from-food totals;
  weight/circumference chart in meals view reusing
  `/api/fitness/body-metrics` (+Deurenberg fat%); ~10 built-in one-tap
  recipes with prep time; weekly PDF report (print CSS)
- Tier 3 (heavier): plate photo scan (vision API → same confirmation
  screen), progress photos (needs storage), weight forecast (linear on
  body-metrics), PWA manifest+SW

WellFIT differentiators worth copying: water-from-food auto-hydration,
natural-language meal correction, per-meal sugar/sodium display, built-in
recipes, body-composition analytics. Our differentiators they lack:
coach→trainee plan model, deterministic instant parsing, bidirectional
units, clinical rule bundles.
