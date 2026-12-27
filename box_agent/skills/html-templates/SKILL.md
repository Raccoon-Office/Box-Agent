---
name: html-templates
description: Use when choosing or applying a visual style to HTML pages, posters, reports, or a slide deck whose authoring workflow is already established. A visual reference library for color, typography and decoration; PPT/PPTX and HTML slide-deck creation starts with the ppt-fast Skill.
keywords: [html, template, visual, mood, style, identity, 模板, 网页风格, 视觉风格, 网页设计]
---

# HTML Templates — Visual DNA Library

A style-constraint library. Match the user's request to one of 32 pre-analyzed design profiles, then apply its color, typography, and decoration rules inside the caller's HTML structure.

For a new PPT/PPTX or HTML slide deck, load `get_skill(skill_name="ppt-fast")`
before composing slides unless that workflow is already active. Use this library directly
for webpages, posters and reports.

## Workflow

Every visual-style request maps to exactly one template. Pick the top-1 without asking the user
to compare templates. This no-question rule applies only to visual-profile selection;
the caller's workflow and required choices still apply.

### 1. Extract

Distill the user's brief into a structured signal block. Infer aggressively when the user didn't say something explicitly — a "周报模板" implies medium-high density and quiet formality even if the user never used those words.

```
intent:          deck | poster | report | landing | dashboard | one-pager
subject:         <one phrase: what is the artifact about>
audience:        投资人 | 客户 | 同事 | 社区 | 公众 | 学术 | 自己
mood_signals:    [<adjectives, extracted or inferred: 克制/活泼/复古/学术/...>]
industry_signals:[<科技/金融/艺术/教育/时尚/游戏/出版/...>]
density_hint:    Low | Medium-Low | Medium | Medium-High | High
scheme_hint:     dark | light | warm | cool | <none>
color_hint:      [<specific colors the user named, if any>]
formality:       low | medium | high
```

Keep this extraction internal — do not surface it to the user.

For business, product, launch, scenario-demo, consulting, board, investor,
training, enterprise enablement, or implementation decks, infer
`density_hint: Medium-High` by default. Use `Low` or `Medium-Low` only when the
user explicitly asks for sparse, cinematic, manifesto, quote-led, gallery-like,
or atmospheric slides. A dark/tech/launch mood is not by itself a reason to
choose a low-density template; the deck still needs enough visible structure to
carry the message.

### 2. Match

If the user supplied a `template_id`, fetch it directly in step 3. Otherwise run this
command once to compare all 32 styles. It returns one row per ID with industries, mood,
density, background and accent colors.

```sh
python scripts/template_catalog.py
```

Run the examples in a shell or use `subprocess.run` with `sys.executable` and an argument
list in Python. Keep stdout and errors in tool results. Do not paste the index or JSON
into the user-facing reply. Score the rows together using these weights:

- mood_tone fit (semantic similarity to `mood_signals`) — **×3**
- industry_fit overlap with `industry_signals` — **×2**
- visual_density alignment with `density_hint` — **×2**
- background and accent alignment with `scheme_hint` / `color_hint` — **×1**
- formality fit (inferred from mood_tone + industry_fit) — **×1**

Pick the highest-scoring entry. Break ties by mood_tone, then industry_fit, then ID.
If the response format allows it, briefly explain the choice.

### 3. Inject

Fetch only the winner. Replace `soft-editorial` with the chosen ID. Reuse the result
throughout this artifact. For an unknown ID, use the index in step 2 to select a valid
alternative and disclose the substitution. Do not retry the same invalid ID.

```sh
python scripts/template_catalog.py soft-editorial
```

Use the complete JSON object to guide the design within the user's requirements.

- `color_palette` gives color descriptions. Each may contain multiple hex values, labels
  or no hex at all. Use the relevant colors and any variants specified by the profile.
- `style_rules_text` defines spacing, contrast, corners, symmetry and grid proportions.
  Choose dimensions that preserve those relationships on the target canvas.
- `typography` is a descriptive string. There is no `font` field. Translate role names
  into sizes, weights, line heights and tracking. Use local fallback fonts for missing
  glyphs or unavailable families, especially on offline pages.
- `decoration_tokens` describes components. Reuse matching styles and simple class names
  where possible. Interpret compound selectors, descendants and pseudo-elements as CSS.
  For example, `card.lemon` corresponds to `class="card lemon"`.

### 4. Compose

Write the HTML using **the user's structural conventions** (their canvas size, wrapper classes, build pipeline, semantic patterns). Apply the visual DNA *inside* that structure.

For copy limits such as “最多 1000 字”, count the human-readable text on the page.
Only impose a source-length or UTF-8 byte limit when the user specifies that unit.
Keep the design intact once the requested text, layout and resource constraints are met.

Preserve required structure, content, accessibility and resource constraints. When a
component differs from the profile, apply the profile's styles to the existing component.

### 5. Verify

For a static, text-based page, check the saved UTF-8 file once. Substitute the actual path
and ID. Add `--require "TEXT"` for each exact phrase the user requires, `--max-text-chars N`
for a requested character limit on body copy and `--standalone` for a self-contained page.

```sh
python scripts/check_html.py page.html soft-editorial
```

The helper normalizes whitespace across line breaks and blocks, preserves inline words,
and ignores text hidden by `hidden` or simple inline styles. Standalone mode also flags
common linked resources including image candidates and SVG references. The helper does
not render the page, execute scripts or compute the CSS cascade.

Review colors, typography, spacing and relevant decorations against the profile. Exact
class and hex matches are hints. Styles can be inherited or defined in a stylesheet.
Avoid tag counts, mandatory inline properties such as `font-weight`, and quotas for
colors or classes. Follow any rendering and publication steps required by the caller.

Skip duplicate checks and rereads. If a check fails, inspect the diagnostics, correct
the page or command, then recheck only the affected requirements.

## When to Extend vs. Restart

- New section in the same artifact → reuse the same profile. Never switch templates mid-artifact.
- Separate artifact → re-run Match from scratch.
- Missing component (timeline, comparison table, etc.) → design a new one using the same color, type, spacing, and border vocabulary so it looks like it belongs in the same family.

## Anti-patterns

- Mixing two profiles in one artifact. Pick one.
- Treating `style_rules_text` as inspiration. It is a spec.
- Replacing required wrapper classes to force a token match.

## Attribution

Visual DNA was distilled from [`zarazhangrui/beautiful-html-templates`](https://github.com/zarazhangrui/beautiful-html-templates) (MIT, © 2026 Zara Zhang).
