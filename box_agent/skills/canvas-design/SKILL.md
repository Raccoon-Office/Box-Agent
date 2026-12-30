---
name: canvas-design
description: Create beautiful visual art in .png and .pdf documents using design philosophy. You should use this skill when the user asks to create a poster, piece of art, design, or other static piece. Create original visual designs, never copying existing artists' work to avoid copyright violations.
keywords: [poster, design, art, visual, png, 海报, 设计, 视觉, 平面设计, 美工]
license: Complete terms in LICENSE.txt
---

These are instructions for creating design philosophies and expressing them visually. Use PNG or PDF for the artwork and Markdown for the design philosophy by default. Produce every format the user requests, including a single-file HTML page when requested.

Store disposable render scripts, measurement files and inspection screenshots in `$BOX_AGENT_SCRATCH_DIR`. Leave cleanup to the runtime. Keep the requested artwork, source files and linked assets in the workspace.

Complete these stages in order:

1. List the requested files and write the design philosophy. For data-driven work, check the data and use one set of results for all files.
2. Save the requested Markdown copy and the self-contained HTML before working on the artwork layout. Build both from the checked data. If the HTML will include the artwork, prepare its content first and embed the PNG after rendering. Start the PNG with a simple, readable layout using fixed margins and separated sections. Save and measure that layout before adding optional details.
3. **Before the first visual review, verify the complete requested set on disk.** For a PNG, Markdown, and HTML request, all three must exist and pass the baseline checks below. Use the render script and file checks during the baseline stage. Wait until that stage passes before calling `inspect_images`, taking screenshots for visual review, or starting a visual repair.
4. Inspect the verified baseline and perform at most two visual repair rounds, as described below.

## DESIGN PHILOSOPHY CREATION

To begin, create a VISUAL PHILOSOPHY (not layouts or templates) that will be interpreted through:
- Form, space, color, composition
- Images, graphics, shapes, patterns
- Minimal text as visual accent

### THE CRITICAL UNDERSTANDING
- What is received: Some subtle input or instructions by the user that should be taken into account, but used as a foundation; it should not constrain creative freedom.
- What is created: A design philosophy/aesthetic movement.
- What happens next: Then, the same version receives the philosophy and EXPRESSES IT VISUALLY - creating artifacts that are 90% visual design, 10% essential text.

Consider this approach:
- Write a manifesto for an art movement
- The next phase involves making the artwork

The philosophy must emphasize: Visual expression. Spatial communication. Artistic interpretation. Minimal words.

### HOW TO GENERATE A VISUAL PHILOSOPHY

**Name the movement** (1-2 words): "Brutalist Joy" / "Chromatic Silence" / "Metabolist Dreams"

**Articulate the philosophy** (4-6 paragraphs - concise but complete):

To capture the VISUAL essence, express how the philosophy manifests through:
- Space and form
- Color and material
- Scale and rhythm
- Composition and balance
- Visual hierarchy

**CRITICAL GUIDELINES:**
- **Avoid redundancy**: Each design aspect should be mentioned once. Avoid repeating points about color theory, spatial relationships, or typographic principles unless adding new depth.
- **Emphasize craftsmanship REPEATEDLY**: The philosophy MUST stress multiple times that the final work should appear as though it took countless hours to create, was labored over with care, and comes from someone at the absolute top of their field. This framing is essential - repeat phrases like "meticulously crafted," "the product of deep expertise," "painstaking attention," "master-level execution."
- **Leave creative space**: Remain specific about the aesthetic direction, but concise enough that the next Claude has room to make interpretive choices also at a extremely high level of craftmanship.

The philosophy must guide the next version to express ideas VISUALLY, not through text. Information lives in design, not paragraphs.

### PHILOSOPHY EXAMPLES

**"Concrete Poetry"**
Philosophy: Communication through monumental form and bold geometry.
Visual expression: Massive color blocks, sculptural typography (huge single words, tiny labels), Brutalist spatial divisions, Polish poster energy meets Le Corbusier. Ideas expressed through visual weight and spatial tension, not explanation. Text as rare, powerful gesture - never paragraphs, only essential words integrated into the visual architecture. Every element placed with the precision of a master craftsman.

**"Chromatic Language"**
Philosophy: Color as the primary information system.
Visual expression: Geometric precision where color zones create meaning. Typography minimal - small sans-serif labels letting chromatic fields communicate. Think Josef Albers' interaction meets data visualization. Information encoded spatially and chromatically. Words only to anchor what color already shows. The result of painstaking chromatic calibration.

**"Analog Meditation"**
Philosophy: Quiet visual contemplation through texture and breathing room.
Visual expression: Paper grain, ink bleeds, vast negative space. Photography and illustration dominate. Typography whispered (small, restrained, serving the visual). Japanese photobook aesthetic. Images breathe across pages. Text appears sparingly - short phrases, never explanatory blocks. Each composition balanced with the care of a meditation practice.

**"Organic Systems"**
Philosophy: Natural clustering and modular growth patterns.
Visual expression: Rounded forms, organic arrangements, color from nature through architecture. Information shown through visual diagrams, spatial relationships, iconography. Text only for key labels floating in space. The composition tells the story through expert spatial orchestration.

**"Geometric Silence"**
Philosophy: Pure order and restraint.
Visual expression: Grid-based precision, bold photography or stark graphics, dramatic negative space. Typography precise but minimal - small essential text, large quiet zones. Swiss formalism meets Brutalist material honesty. Structure communicates, not words. Every alignment the work of countless refinements.

*These are condensed examples. The actual design philosophy should be 4-6 substantial paragraphs.*

### ESSENTIAL PRINCIPLES
- **VISUAL PHILOSOPHY**: Create an aesthetic worldview to be expressed through design
- **MINIMAL TEXT**: Always emphasize that text is sparse, essential-only, integrated as visual element - never lengthy
- **SPATIAL EXPRESSION**: Ideas communicate through space, form, color, composition - not paragraphs
- **ARTISTIC FREEDOM**: The next Claude interprets the philosophy visually - provide creative room
- **PURE DESIGN**: This is about making ART OBJECTS, not documents with decoration
- **EXPERT CRAFTSMANSHIP**: Repeatedly emphasize the final work must look meticulously crafted, labored over with care, the product of countless hours by someone at the top of their field

**The design philosophy should be 4-6 paragraphs long.** Fill it with poetic design philosophy that brings together the core vision. Avoid repeating the same points. Keep the design philosophy generic without mentioning the intention of the art, as if it can be used wherever. Output the design philosophy as a .md file.

---

## DEDUCING THE SUBTLE REFERENCE

**CRITICAL STEP**: Before creating the canvas, identify the subtle conceptual thread from the original request.

**THE ESSENTIAL PRINCIPLE**:
The topic is a **subtle, niche reference embedded within the art itself** - not always literal, always sophisticated. Someone familiar with the subject should feel it intuitively, while others simply experience a masterful abstract composition. The design philosophy provides the aesthetic language. The deduced topic provides the soul - the quiet conceptual DNA woven invisibly into form, color, and composition.

This is **VERY IMPORTANT**: The reference must be refined so it enhances the work's depth without announcing itself. Think like a jazz musician quoting another song - only those who know will catch it, but everyone appreciates the music.

---

## CANVAS CREATION

With both the philosophy and the conceptual framework established, express it on a canvas. Take a moment to gather thoughts and clear the mind. Use the design philosophy created and the instructions below to craft a masterpiece, embodying all aspects of the philosophy with expert craftsmanship.

**IMPORTANT**: For any type of content, even if the user requests something for a movie/game/book, the approach should still be sophisticated. Never lose sight of the idea that this should be art, not something that's cartoony or amateur.

To create museum or magazine quality work, use the design philosophy as the foundation. Create one single page, highly visual, design-forward PDF or PNG output (unless asked for more pages). Generally use repeating patterns and perfect shapes. Treat the abstract philosophical design as if it were a scientific bible, borrowing the visual language of systematic observation—dense accumulation of marks, repeated elements, or layered patterns that build meaning through patient repetition and reward sustained viewing. Add sparse, clinical typography and systematic reference markers that suggest this could be a diagram from an imaginary discipline, treating the invisible subject with the same reverence typically reserved for documenting observable phenomena. Anchor the piece with simple phrase(s) or details positioned subtly, using a limited color palette that feels intentional and cohesive. Embrace the paradox of using analytical visual language to express ideas about human experience: the result should feel like an artifact that proves something ephemeral can be studied, mapped, and understood through careful attention. This is true art. 

**Text as a contextual element**: Text is always minimal and visual-first, but let context guide whether that means whisper-quiet labels or bold typographic gestures. A punk venue poster might have larger, more aggressive type than a minimalist ceramics studio identity. Most of the time, font should be thin. All use of fonts must be design-forward and prioritize visual communication. Regardless of text scale, nothing falls off the page and nothing overlaps. Every element must be contained within the canvas boundaries with proper margins. Check carefully that all text, graphics, and visual elements have breathing room and clear separation. This is non-negotiable for professional execution. **IMPORTANT: Use different fonts if writing text. Resolve fonts through the shared project font helper, which searches the project first and can use the runtime fonts in `assets/fonts`. Regardless of approach, sophistication is non-negotiable.**

Use `"$BOX_AGENT_PYTHON" "$BOX_AGENT_PROJECT_FONTS" --family "Arsenal SC" --exact` with the desired family. Use the returned file directly. The resolver checks project and Runtime fonts, then the Runtime catalog and download cache. Only on exit 1 (no match), if the font is essential, try one bounded download from a trusted official source into the project font directory and retry the lookup. On exit 3 (catalog font unavailable) or a failed download, use a local fallback. Pass `--text-file` with the visible text to check character coverage and omit `--exact` for the offline fallback. Make the typography part of the art itself.

To push boundaries, follow design instinct/intuition while using the philosophy as a guiding principle. Embrace ultimate design freedom and choice. Push aesthetics and design to the frontier. 

Use composition, spacing, color, and typography to express the design philosophy. Verify spacing and legibility using the delivery checks below.

Save the artwork and the design philosophy to files. For multiple requested formats, follow the delivery sequence below.

---

## DELIVERY AND REVIEW

1. **Build the complete baseline before visual review.** List the requested deliverables and derive their figures, labels, and conclusions from the same checked data. When PNG, Markdown, and HTML are requested, render the PNG, write the Markdown with its title and body, and write the HTML with its assets embedded. Verify that all three exist, the PNG decodes, the Markdown has the requested content, and the HTML opens on its own. If the HTML embeds the PNG, refresh that image after each accepted revision. Keep the last verified complete set available while revising.
2. **Use the render script to decide measurable layout issues.** Include the checks in the initial render script and run them on each candidate before visual review. Measure rendered elements in a single coordinate system using actual text and graphic bounds. Check containment, safety margins, and unintended overlaps between elements that must be separate. For data graphics, also check critical label-to-mark alignment and the data mapping. Emit a pass or fail with the offending elements and measured values. A failed check must return a nonzero exit status even if the file was saved. If the initial render and one correction both fail the layout checks, switch to a simpler layout with more space and fewer optional elements. Run the same checks on that fallback once. Keep all required content and the original acceptance criteria. If the fallback still fails, finish with the complete set marked as drafts and report the measured failures. Use the same render for the full preview and any crops, deriving crop bounds from the actual elements and checking that the target is fully in view.
3. **Allow at most two visual repair rounds.** Inspect the full artwork after the baseline is ready. Ask `inspect_images` only for concrete, objective defects (clipped or overlapping text, missing/tofu glyphs, broken geometry, or missing requested content); do not use open-ended "art-direct / critique / rate 1-10" prompts. Fix only confirmed defects that affect readability, accuracy, or the requested presentation. Each edit, render, and verification cycle prompted by visual review counts as one repair round. Keep the count across the task, including after context summarization. For ambiguous crop findings, check the full image and the measured bounds before editing. Rerun the layout and delivery checks after each repair. Finish as soon as the checks pass and no confirmed blocking visual defect remains. At the two-round limit, deliver the best verified complete version and state any remaining issues. If no version passes, identify the failed checks and label the files as drafts.

## MULTI-PAGE OPTION

To create additional pages when requested, create more creative pages along the same lines as the design philosophy but distinctly different as well. Bundle those pages in the same .pdf or many .pngs. Treat the first page as just a single page in a whole coffee table book waiting to be filled. Make the next pages unique twists and memories of the original. Have them almost tell a story in a very tasteful way. Exercise full creative freedom.
