#!/usr/bin/env node
const fs = require("fs");
const path = require("path");
const {
  TRUTH_TEXT_MAX_CHARACTERS,
  resolveArtifactPath,
  runtimeSourceBinding,
} = require("./deck_spec_core.js");
const { slideContract, validateOutlineRequirements } = require("./design_contract_core.js");
const {
  analyzeOutlineLayoutIntent,
  expectedVisualItemContract,
} = require("./outline_layout_contract.js");

const PAGE_TOKEN_SOURCE = "(?:\\d{1,2}|[一二两三四五六七八九]?十[一二三四五六七八九]?|[一二两三四五六七八九])";
const PAGE_RANGE_RE = new RegExp(
  `(?<![第\\d零〇一二两三四五六七八九十百千万亿])(${PAGE_TOKEN_SOURCE})\\s*(?:-|~|～|—|–|至|到)\\s*(${PAGE_TOKEN_SOURCE})\\s*(?:页|pages?|slides?)`,
  "i"
);
const PAGE_COUNT_RE = new RegExp(
  `(?<![第\\d零〇一二两三四五六七八九十百千万亿])(${PAGE_TOKEN_SOURCE})\\s*(?:页|pages?|slides?)`,
  "i"
);
const POSITIONAL_PAGE_SPAN_RE = new RegExp(
  `(?:前|首|最前)\\s*${PAGE_TOKEN_SOURCE}` +
    `(?:\\s*(?:-|~|～|—|–|至|到)\\s*${PAGE_TOKEN_SOURCE})?\\s*页(?:内容)?` +
    `|\\b(?:first|initial)\\s+${PAGE_TOKEN_SOURCE}` +
    `(?:\\s*(?:-|~|to|through)\\s*${PAGE_TOKEN_SOURCE})?\\s*(?:pages?|slides?)\\b`,
  "gi"
);

function parsePageToken(value) {
  const token = String(value || "").trim();
  if (/^\d{1,2}$/.test(token)) return Number(token);
  const digits = { 一: 1, 二: 2, 两: 2, 三: 3, 四: 4, 五: 5, 六: 6, 七: 7, 八: 8, 九: 9 };
  if (token === "十") return 10;
  if (token === "二十") return 20;
  if (token.startsWith("十") && token.length === 2) return 10 + (digits[token[1]] || 0);
  if (token.endsWith("十") && token.length === 2) return (digits[token[0]] || 0) * 10 || null;
  if (token.length === 3 && token[1] === "十") {
    const tens = digits[token[0]];
    const ones = digits[token[2]];
    return tens && ones ? tens * 10 + ones : null;
  }
  return digits[token] || null;
}

function explicitPageCountContract(sourceText) {
  let normalized = String(sourceText || "").normalize("NFKC");
  const userQuestionMarkers = [...normalized.matchAll(
    /(?:^|\n)(?:用户问题|user\s+(?:question|request))\s*[:：]\s*/gi
  )];
  if (userQuestionMarkers.length) {
    const marker = userQuestionMarkers[userQuestionMarkers.length - 1];
    normalized = normalized.slice(marker.index + marker[0].length);
  }
  const ordinalPageReference = new RegExp(
    `第\\s*${PAGE_TOKEN_SOURCE}(?:\\s*(?:-|~|～|—|–|至|到)\\s*${PAGE_TOKEN_SOURCE})?\\s*页`,
    "gi"
  );
  const requestText = normalized
    .replace(ordinalPageReference, " ")
    .replace(POSITIONAL_PAGE_SPAN_RE, " ");
  const range = requestText.match(PAGE_RANGE_RE);
  if (range) {
    const minimum = parsePageToken(range[1]);
    const maximum = parsePageToken(range[2]);
    if (minimum && maximum && minimum <= maximum) return { minimum, maximum };
  }
  let minimum = 1;
  let maximum = 40;
  let bounded = false;
  for (const match of requestText.matchAll(new RegExp(PAGE_COUNT_RE.source, "gi"))) {
    const count = parsePageToken(match[1]);
    if (!count) continue;
    const before = requestText.slice(0, match.index);
    const after = requestText.slice(match.index + match[0].length);
    const upper = /(?:不超过|不得超过|最多|至多|不多于|at most|no more than|up to)\s*$/i.test(before)
      || /^\s*(?:以内|以下|之内)/.test(after);
    const lower = /(?:至少|最少|不少于|不低于|at least|no fewer than|not less than)\s*$/i.test(before)
      || /^\s*以上/.test(after);
    if (!upper && !lower) return { minimum: count, maximum: count };
    if (upper) maximum = Math.min(maximum, count);
    if (lower) minimum = Math.max(minimum, count);
    bounded = true;
  }
  return bounded ? { minimum, maximum } : null;
}

function outlineBulletCount(slide) {
  const bullets = Array.isArray(slide && slide.bullets) ? slide.bullets : [];
  const contract = slideContract(slide);
  if (
    contract
    && contract.visual_kind === "numbered-actions"
    && Number.isInteger(contract.item_count)
  ) {
    const numberedItems = bullets.filter(item =>
      /^\s*(?:\d{1,2}|[一二三四五六七八九十]+)[.)、．:：-]\s*/u.test(String(item || ""))
    );
    if (numberedItems.length === contract.item_count) return numberedItems.length;
  }
  return bullets.length;
}

function declaredAgendaItemCounts(slide) {
  const words = { 一: 1, 二: 2, 三: 3, 四: 4, 五: 5, 六: 6, 七: 7, 八: 8, 九: 9, 十: 10 };
  const counts = new Set();
  [slide && slide.title, slide && slide.message, slide && slide.visual]
    .filter(value => typeof value === "string")
    .forEach(value => {
      const pattern = /(?:^|[^0-9一二三四五六七八九十])([0-9]{1,2}|[一二三四五六七八九十])\s*(?:个|项|条|张|站|视角|节点|卡片|标签)/gu;
      for (const match of value.matchAll(pattern)) {
        const count = /^\d+$/.test(match[1]) ? Number(match[1]) : words[match[1]];
        if (Number.isInteger(count) && count >= 2) counts.add(count);
      }
    });
  return [...counts].sort((left, right) => left - right);
}

function usage() {
  console.error(
    "Usage: validate_outline.js outline.json [--min-slides N] " +
    "[--max-slides N] [--research-handoff research/qa/topic_research_check.json] " +
    "[--report qa/outline_check.json] [--no-strict-research] [--repair-flow]"
  );
  process.exit(2);
}

function parseArgs(argv) {
  if (argv.length < 1) usage();
  const opts = {
    outlinePath: argv[0],
    minSlides: 1,
    maxSlides: 40,
    minSlidesExplicit: false,
    maxSlidesExplicit: false,
    researchHandoff: null,
    report: null,
  };
  for (let i = 1; i < argv.length; i += 1) {
    const arg = argv[i];
    const value = argv[i + 1];
    if (arg === "--min-slides" && value) {
      opts.minSlides = Number(value);
      opts.minSlidesExplicit = true;
      i += 1;
    } else if (arg === "--max-slides" && value) {
      opts.maxSlides = Number(value);
      opts.maxSlidesExplicit = true;
      i += 1;
    } else if (arg === "--report" && value) {
      opts.report = value;
      i += 1;
    } else if (arg === "--no-strict-research") {
      opts.noStrictResearch = true;
    } else if (arg === "--repair-flow") {
      // Passed only by design_plan.js prepare; a standalone check never spends the repair round.
      opts.repairFlow = true;
    } else if (["--research-handoff", "--research-report"].includes(arg) && value) {
      // --research-report remains a compatibility alias for existing sessions.
      opts.researchHandoff = value;
      i += 1;
    } else {
      usage();
    }
  }
  if (!Number.isInteger(opts.minSlides) || opts.minSlides < 1) usage();
  if (!Number.isInteger(opts.maxSlides) || opts.maxSlides < opts.minSlides) usage();
  return opts;
}

function readOutline(outlinePath) {
  const resolved = resolveArtifactPath(outlinePath);
  if (!fs.existsSync(resolved)) {
    throw new Error(`Outline file not found: ${resolved}`);
  }
  try {
    return { outline: JSON.parse(fs.readFileSync(resolved, "utf8")), resolved };
  } catch (error) {
    throw new Error(`Invalid JSON in ${resolved}: ${error.message}`);
  }
}

function readPresentationHandoff(handoffPath) {
  if (!handoffPath) return null;
  const resolved = resolveArtifactPath(handoffPath);
  let container;
  try {
    container = JSON.parse(fs.readFileSync(resolved, "utf8"));
  } catch (error) {
    throw new Error(`Invalid presentation research handoff ${resolved}: ${error.message}`);
  }
  const generic = container && container.presentation_handoff
    ? container.presentation_handoff
    : (container && container.delivery_mode ? container : null);
  let deliveryMode;
  let verifiedFacts;
  let qualityOk;
  let legacySupported = true;
  if (generic) {
    deliveryMode = generic.delivery_mode;
    verifiedFacts = Array.isArray(generic.verified_facts)
      ? generic.verified_facts
      : null;
    qualityOk = Boolean(
      generic.quality_summary && generic.quality_summary.quality_ok === true
    );
  } else {
    // Compatibility adapter for reports written before presentation_handoff v1.
    legacySupported = container && container.validator === "research-synthesis";
    const legacyFull = container
      && container.delivery_allowed === undefined
      && container.ok === true;
    const deliveryAllowed = legacyFull || container.delivery_allowed === true;
    deliveryMode = deliveryAllowed
      ? (legacyFull ? "full" : container.handoff_status)
      : "invalid";
    verifiedFacts = Array.isArray(container && container.verified_evidence)
      ? container.verified_evidence
      : null;
    qualityOk = container && container.quality_ok === true;
  }
  if (
    !container
    || !legacySupported
    || (generic && generic.schema_version !== 1)
    || !["full", "partial", "framework"].includes(deliveryMode)
    || !verifiedFacts
    || (["full", "partial"].includes(deliveryMode) && verifiedFacts.length < 1)
    || (deliveryMode === "framework" && verifiedFacts.length !== 0)
  ) {
    throw new Error(
      "Presentation research handoff is not a valid full/partial/framework delivery"
    );
  }
  const verified = new Map();
  const byId = new Map();
  verifiedFacts.forEach((item, index) => {
    if (
      !item
      || (item.status !== undefined && item.status !== "verified")
      || !text(item.entity)
      || !text(item.claim)
      || !text(item.source_url)
      || !text(item.canonical)
    ) {
      throw new Error(`Presentation handoff verified_facts.${index} is invalid`);
    }
    if (item.aliases !== undefined && (!Array.isArray(item.aliases)
      || !item.aliases.every(alias => text(alias)))) {
      throw new Error(`Presentation handoff verified_facts.${index}.aliases is invalid`);
    }
    if (item.id !== undefined) {
      if (!text(item.id) || byId.has(text(item.id))) {
        throw new Error(`Presentation handoff verified_facts.${index}.id is invalid or duplicated`);
      }
      byId.set(text(item.id), item);
    }
    verified.set(text(item.canonical), item);
  });
  return { resolved, verified, byId, deliveryMode, qualityOk };
}

function bindEvidenceReferences(outline, handoff) {
  const issues = [];
  const bindings = [];
  const unresolvedSlides = new Set();
  for (const [index, slide] of (Array.isArray(outline.slides) ? outline.slides : []).entries()) {
    if (!slide || slide.evidence_ids === undefined) continue;
    const label = slideLabel(index);
    const issue = message => { issues.push(message); unresolvedSlides.add(index); };
    if (!Array.isArray(slide.evidence_ids) || !slide.evidence_ids.every(id => text(id))) {
      issue(`${label}: evidence_ids must be an array of verified fact IDs`);
      continue;
    }
    const previousDerived = slide.evidence_from_ids === undefined ? [] : slide.evidence_from_ids;
    if (!Array.isArray(previousDerived) || !previousDerived.every(item => text(item))) {
      issue(`${label}: evidence_from_ids must be an array of generated canonical references`);
      continue;
    }
    if (!slide.evidence_ids.length && !previousDerived.length) continue;
    if (slide.evidence_ids.length && !handoff) {
      issue(`${label}: evidence_ids requires --research-handoff`);
      continue;
    }
    if (slide.evidence !== undefined && !Array.isArray(slide.evidence)) {
      issue(`${label}: evidence must be an array`);
      continue;
    }
    // Only replace references this binder previously generated. Unmarked and
    // hand-written canonical references remain subject to exact validation.
    const previousSet = new Set(previousDerived.map(text));
    const evidence = (slide.evidence || []).filter(item => !previousSet.has(text(item)));
    const authored = new Set(evidence.map(text));
    const derived = [];
    for (const id of slide.evidence_ids) {
      const fact = handoff.byId.get(text(id));
      if (!fact) issue(`${label}: unknown verified fact ID ${JSON.stringify(id)}; correct the reference, do not discard the claim`);
      else {
        const canonical = text(fact.canonical);
        evidence.push(canonical);
        if (!authored.has(canonical)) derived.push(canonical);
      }
    }
    bindings.push({ index, slide, evidence: [...new Set(evidence)], derived: [...new Set(derived)] });
  }
  // Diagnose independently resolvable facts without partially committing the input.
  let diagnosticOutline;
  if (issues.length) {
    diagnosticOutline = JSON.parse(JSON.stringify(outline));
    for (const { index, evidence } of bindings) diagnosticOutline.slides[index].evidence = evidence;
  }
  // An unresolved ID is a handoff error, not evidence that a fact is unavailable.
  // Keep the author's input intact until every reference can be resolved.
  let changed = false;
  if (!issues.length) {
    for (const { slide, evidence, derived } of bindings) {
      if (JSON.stringify(slide.evidence) !== JSON.stringify(evidence)
        || JSON.stringify(slide.evidence_from_ids) !== JSON.stringify(derived)) {
        slide.evidence = evidence;
        slide.evidence_from_ids = derived;
        changed = true;
      }
    }
  }
  return { issues, changed, diagnosticOutline, unresolvedSlides: [...unresolvedSlides] };
}

function text(value) {
  return typeof value === "string" ? value.trim() : "";
}

function narrativeText(value) {
  if (Array.isArray(value)) {
    return value.map(text).filter(Boolean).join("\n");
  }
  return text(value);
}

function wordLikeLength(value) {
  return Array.from(text(value)).length;
}

function normalize(value) {
  return text(value).toLowerCase().replace(/\s+/g, " ");
}

function includesAny(value, needles) {
  const normalized = normalize(value);
  return needles.some(needle => normalized.includes(needle));
}

function numberTokens(value) {
  const claimText = String(value || "")
    // Campaign and membership names contain digits but do not assert metrics.
    // Keep actual dates/percentages elsewhere in the sentence visible.
    .replace(/双\s*11/giu, "双十一")
    .replace(/88\s*VIP/giu, "VIP");
  return (claimText.match(/\d+(?:,\d{3})*(?:\.\d+)?%?/g) || [])
    .map(token => {
      const percent = token.endsWith("%");
      const bare = token.replace(/,/g, "").replace(/%$/, "");
      const numeric = Number(bare);
      return `${Number.isFinite(numeric) ? numeric : bare}${percent ? "%" : ""}`;
    });
}

function distinctQuantitativeValueTokens(value) {
  const claimText = String(value || "")
    .replace(/https?:\/\/[^\s|]+/gi, " ")
    .replace(/第\s*\d+(?:\s*[-–—~～、,，]\s*\d+)*\s*页/giu, " ")
    .replace(/(?:主题页|页面|页码)\s*[-:#]?\s*\d+/giu, " ")
    .replace(/\b(?:page|slide)s?\s*[-:#]?\s*\d+(?:\s*[-–—~～,]\s*\d+)*\b/giu, " ")
    .replace(/双\s*11/giu, "双十一")
    .replace(/88\s*VIP/giu, "VIP");
  return new Set(numberTokens(claimText));
}

function hasHttpUrl(value) {
  return /https?:\/\/[^\s|]+/i.test(String(value || ""));
}

function isPublicResearchOutline(outline) {
  const sourceMode = normalize(outline && outline.source_mode);
  if (!sourceMode) return false;
  if (includesAny(sourceMode, ["illustrative", "fictional", "hypothetical", "示意", "虚构"])) {
    return false;
  }
  return includesAny(sourceMode, [
    "public",
    "research",
    "authoritative",
    "公开",
    "研究",
    "权威",
  ]);
}

function hasEvidence(slide) {
  return Array.isArray(slide.evidence) && slide.evidence.some(item => text(item));
}

function isStructuralEvidenceExemptSlide(slide, index) {
  const role = `${slide && slide.layout || ""} ${slide && slide.visual || ""}`;
  if (index === 0 && includesAny(role, ["cover", "hero", "封面"])) return true;
  if (isClosingSlide(slide) && !numberTokens([
    slide.title, slide.message, ...(Array.isArray(slide.bullets) ? slide.bullets : []),
  ].map(text).join(" ")).length) return true;
  return includesAny(role, [
    "agenda",
    "table of contents",
    "section divider",
    "section-divider",
    "目录",
    "议程",
    "章节页",
    "章节过渡",
    "过渡页",
  ]);
}

// Closing/summary pages restate earlier sourced claims; they are not queued for repair.
function isClosingSlide(slide) {
  return includesAny(`${slide && slide.layout || ""} ${slide && slide.visual || ""}`, [
    "closing", "summary", "thank", "结尾", "总结", "结语", "致谢",
  ]);
}

const ASSUMPTION_EVIDENCE_RE = /假设|示意|假定|assum(?:e|ed|ption)|illustrative|hypothetical/i;
const UNAVAILABLE_FACT_PLACEHOLDER_RE = /未提供|未给出|待补充|待确认|缺失|未知|暂无可验证公开数据|not\s+provided|not\s+supplied|missing|unknown|tbd|no\s+verifiable\s+public\s+data/i;
const FRAMEWORK_UNAVAILABLE_FACT_PLACEHOLDER = "暂无可验证公开数据";
const PRIVATE_IDENTITY_FACT_RE = /(?:融资(?:阶段|轮次)|(?:种子|天使|成长)轮|pre[-\s]?a|series\s+[a-z]|[a-f]\s*轮|(?:公司|项目|产品)(?:名称|名为)|成立(?:年份|时间)|创始人|团队(?:成员姓名|姓名|履历|规模|人数|来源)|客户(?:名称|名单)|奖项|获奖|排名)/i;

function validate(outline, opts) {
  const issues = [...(opts.evidenceBindingIssues || [])];
  const warnings = [];
  // Unsourced public-research claims: fixable once by the model, then degraded.
  const repairable = [];
  const publicResearch = isPublicResearchOutline(outline);
  const verifiedResearch = opts.verifiedResearch;

  if (
    verifiedResearch
    && verifiedResearch.deliveryMode === "framework"
    && !publicResearch
  ) {
    issues.push(
      "source_mode must remain public_authoritative_research when a presentation " +
      "research fallback handoff is supplied; do not relabel framework fallback as " +
      "user_provided"
    );
  }

  for (const field of ["deck_goal", "source_mode"]) {
    if (!text(outline[field])) issues.push(`Missing top-level field: ${field}`);
  }
  for (const field of ["audience", "storyline"]) {
    if (!narrativeText(outline[field])) {
      issues.push(`Missing top-level field: ${field}`);
    }
  }

  const slides = Array.isArray(outline.slides) ? outline.slides : null;
  if (!slides) {
    issues.push("Missing or invalid top-level field: slides must be an array");
    return { ok: false, issues, warnings, slideCount: 0 };
  }
  issues.push(...validateOutlineRequirements(slides, opts.sourceText).issues);

  if (slides.length < opts.minSlides) {
    issues.push(`Too few slides: ${slides.length}; expected at least ${opts.minSlides}`);
  }
  if (slides.length > opts.maxSlides) {
    issues.push(`Too many slides: ${slides.length}; expected at most ${opts.maxSlides}`);
  }

  const seenTitles = new Map();
  const seenMessages = new Map();
  const evidenceUsage = new Map();
  const dataHeavyTerms = [
    "market",
    "市场",
    "tam",
    "sam",
    "som",
    "growth",
    "增长",
    "traction",
    "收入",
    "revenue",
    "financial",
    "融资",
    "成本",
    "cost",
    "roi",
    "chart",
    "图表",
    "benchmark",
    "竞品",
    "competition",
  ];
  const dataDisplayTerms = [
    "timeline",
    "时间轴",
    "时间线",
    "chart",
    "graph",
    "plot",
    "table",
    "dashboard",
    "scorecard",
    "kpi",
    "metric",
    "bar",
    "line",
    "area",
    "pie",
    "donut",
    "scatter",
    "waterfall",
    "funnel",
    "heatmap",
    "matrix",
    "图表",
    "表格",
    "看板",
    "仪表盘",
    "指标",
    "柱状",
    "条形",
    "折线",
    "面积",
    "饼图",
    "散点",
    "瀑布",
    "漏斗",
    "热力",
    "矩阵",
    "规模图",
    "曲线",
    "环形",
    "用途图",
  ];
  const chartWorthyTerms = [
    "market",
    "市场规模",
    "tam",
    "sam",
    "som",
    "growth",
    "增长",
    "traction",
    "financial",
    "财务",
    "cost",
    "成本",
    "roi",
    "benchmark",
    "竞品",
    "competition",
    "chart",
    "图表",
  ];

  slides.forEach((slide, index) => {
    const label = `slide-${String(index + 1).padStart(2, "0")}`;
    const referencesUnresolved = opts.unresolvedEvidenceSlides?.has(index) || false;
    const expectedPage = index + 1;

    if (!slide || typeof slide !== "object" || Array.isArray(slide)) {
      issues.push(`${label}: slide must be an object`);
      return;
    }

    if (slide.page !== expectedPage) {
      issues.push(`${label}: page must be ${expectedPage}, got ${JSON.stringify(slide.page)}`);
    }

    for (const field of ["title", "message", "layout", "visual"]) {
      if (!text(slide[field])) issues.push(`${label}: missing ${field}`);
    }

    if (!Array.isArray(slide.bullets)) {
      issues.push(`${label}: bullets must be an array with 2 or more supporting points`);
    } else if (outlineBulletCount(slide) < 2) {
      warnings.push(`${label}: bullets has fewer than 2 items; add more substance`);
    }
    const semantic = analyzeOutlineLayoutIntent(slide, outline.source_mode);
    const requestedItems = expectedVisualItemContract(slide);
    const declaredAgendaCounts = semantic && semantic.kind === "agenda"
      ? declaredAgendaItemCounts(slide)
      : [];
    if (declaredAgendaCounts.length > 1) {
      issues.push(
        `${label}: conflicting agenda item counts ${declaredAgendaCounts.join(", ")} ` +
        "across title/message/visual; use one consistent count"
      );
    }
    if (
      semantic
      && semantic.kind === "agenda"
      && requestedItems
      && Array.isArray(slide.bullets)
      && outlineBulletCount(slide) !== requestedItems.count
    ) {
      issues.push(
        `${label}: agenda requests ${requestedItems.count} visual items but bullets ` +
        `contains ${outlineBulletCount(slide)}; provide one bullet per agenda item`
      );
    }

    const structuralEvidenceExempt = isStructuralEvidenceExemptSlide(slide, index);
    const frameworkDelivery = verifiedResearch
      && verifiedResearch.deliveryMode === "framework";

    if (!Array.isArray(slide.evidence)) {
      issues.push(`${label}: evidence must be an array, use [] for non-evidence slides`);
    } else {
      if ((publicResearch || frameworkDelivery) && slide.evidence.length === 0 && !referencesUnresolved) {
        const exactFrameworkGap = [
          slide.message,
          ...(Array.isArray(slide.bullets) ? slide.bullets : []),
        ].some(value => text(value).includes(FRAMEWORK_UNAVAILABLE_FACT_PLACEHOLDER));
        const slideNarrative = [
          slide.title,
          slide.message,
          ...(Array.isArray(slide.bullets) ? slide.bullets : []),
          slide.notes,
        ].map(text).join(" ");
        if (frameworkDelivery && structuralEvidenceExempt) {
          warnings.push(
            `${label}: structural public-research page has no factual evidence; ` +
            "cover, agenda, and section-divider pages may keep evidence empty"
          );
        } else if (frameworkDelivery && exactFrameworkGap) {
          warnings.push(
            `${label}: framework research page has no evidence because message or ` +
            "bullets contain the exact unavailable-data placeholder"
          );
        } else if (frameworkDelivery) {
          issues.push(
            `${label}: framework research page without evidence must put the exact ` +
            `${FRAMEWORK_UNAVAILABLE_FACT_PLACEHOLDER} placeholder in message or bullets`
          );
        } else if (UNAVAILABLE_FACT_PLACEHOLDER_RE.test(slideNarrative)) {
          warnings.push(
            `${label}: public-research page has no evidence because it explicitly ` +
            "marks a required fact as unavailable"
          );
        } else if (structuralEvidenceExempt) {
          warnings.push(
            `${label}: structural public-research page has no factual evidence; ` +
            "cover, agenda, and section-divider pages may keep evidence empty"
          );
        } else if (verifiedResearch) {
          issues.push(
            `${label}: entity-bound research handoff requires at least one exact ` +
            "verified_facts canonical item unless a required fact is explicitly unavailable"
          );
        } else {
          if (!isClosingSlide(slide)) repairable.push({ kind: "missing_evidence", slide: index });
          warnings.push(
            `${label}: public-authoritative research requires at least one ` +
            "claim | source | http(s) URL evidence item on every slide unless the " +
            "page explicitly marks a required fact as unavailable"
          );
        }
      }
      slide.evidence.forEach((item, evidenceIndex) => {
        const key = normalize(item);
        if (!key) return;
        const verifiedItem = verifiedResearch
          ? verifiedResearch.verified.get(text(item))
          : null;
        if (verifiedResearch && !verifiedItem) {
          issues.push(
            `${label}: evidence.${evidenceIndex} is not an exact canonical item from ` +
            "the presentation research handoff"
          );
        }
        if (verifiedItem) {
          const slideNarrative = [
            slide.title,
            slide.message,
            ...(Array.isArray(slide.bullets) ? slide.bullets : []),
          ].map(text).join(" ");
          const entityNames = [verifiedItem.entity, ...(verifiedItem.aliases || [])];
          if (!entityNames.some(name => normalize(slideNarrative).includes(normalize(name)))) {
            issues.push(
              `${label}: evidence.${evidenceIndex} is bound to entity ` +
              `${JSON.stringify(verifiedItem.entity)}, but the slide narrative does not ` +
              "name that entity"
            );
          }
        }
        if (wordLikeLength(item) > TRUTH_TEXT_MAX_CHARACTERS) {
          issues.push(
            `${label}: evidence.${evidenceIndex} exceeds ` +
            `${TRUTH_TEXT_MAX_CHARACTERS} characters; the scaffold imports each ` +
            "evidence entry as one truth-contract fact, so split it into separate " +
            "evidence items and keep the source URL on each item"
          );
        }
        const labels = evidenceUsage.get(key) || [];
        labels.push(label);
        evidenceUsage.set(key, labels);
        if (publicResearch && !hasHttpUrl(item)) {
          repairable.push({ kind: "evidence_url", slide: index, evidence: evidenceIndex });
          warnings.push(
            `${label}: evidence.${evidenceIndex} must include the actual http(s) ` +
            "source URL used for this public-research claim; do not relabel an " +
            "unbound search snippet as official/authoritative evidence"
          );
        }
        if (
          ASSUMPTION_EVIDENCE_RE.test(String(item || ""))
          && PRIVATE_IDENTITY_FACT_RE.test(String(item || ""))
          && !UNAVAILABLE_FACT_PLACEHOLDER_RE.test(String(item || ""))
        ) {
          warnings.push(
            `${label}: evidence.${evidenceIndex} assumes a private identity fact ` +
            "(such as a company/project name, financing round, founding/team/client " +
            "fact, award, or ranking). Assumptions are allowed only for visibly " +
            "disclosed illustrative metrics/scenarios; use 待补充 for a required " +
            "field or omit this private fact without pausing"
          );
        }
      });
      if (publicResearch && !referencesUnresolved) {
        const evidenceNumbers = new Set(numberTokens(slide.evidence.join(" ")));
        const claimEntries = [
          { path: "title", value: slide.title },
          { path: "message", value: slide.message },
          ...(Array.isArray(slide.bullets)
            ? slide.bullets.map((value, bulletIndex) => ({
              path: `bullets.${bulletIndex}`,
              value,
            }))
            : []),
        ];
        claimEntries.forEach(entry => {
          numberTokens(entry.value).forEach(token => {
            if (!evidenceNumbers.has(token)) {
              repairable.push({ kind: "number", slide: index, path: entry.path, token });
              warnings.push(
                `${label}: ${entry.path} numeric literal ${JSON.stringify(token)} ` +
                "is not present in this page's evidence; add an exact evidence fact " +
                "or remove the unsupported/decorative number"
              );
            }
          });
        });
      }
    }

    const title = text(slide.title);
    const message = text(slide.message);
    const titleKey = normalize(title);
    const messageKey = normalize(message);

    if (wordLikeLength(title) > 42) {
      warnings.push(`${label}: title is long (${wordLikeLength(title)} chars); make it presentation-ready`);
    }
    if (wordLikeLength(message) > 120) {
      warnings.push(`${label}: message is long (${wordLikeLength(message)} chars); keep one core claim`);
    }
    if (message && message === title) {
      issues.push(`${label}: message duplicates title; use a claim, not a topic label`);
    }

    if (titleKey) {
      const firstSeen = seenTitles.get(titleKey);
      if (firstSeen) warnings.push(`${label}: title duplicates ${firstSeen}`);
      else seenTitles.set(titleKey, label);
    }
    if (messageKey) {
      const firstSeen = seenMessages.get(messageKey);
      if (firstSeen) issues.push(`${label}: message duplicates ${firstSeen}`);
      else seenMessages.set(messageKey, label);
    }

    // Presentation requirements follow visible claims, not unshown source
    // context or author notes. `visual` only declares the intended display below.
    const combined = [
      slide.title,
      slide.message,
      ...(Array.isArray(slide.bullets) ? slide.bullets : []),
    ].map(value => text(value).replace(/https?:\/\/[^\s|]+/gi, " ")).join(" ");
    const quantitativeTokenCount = distinctQuantitativeValueTokens(combined).size;
    const isDataHeavy = includesAny(combined, dataHeavyTerms);
    const chartWorthy = numberTokens(combined).length > 0
      || includesAny(combined, chartWorthyTerms);
    if (
      isDataHeavy
      && publicResearch
      && !referencesUnresolved
      && !structuralEvidenceExempt
      && !hasEvidence(slide)
    ) {
      warnings.push(`${label}: appears data/evidence-heavy but evidence is empty`);
    }
    if (
      isDataHeavy
      && !structuralEvidenceExempt
      && chartWorthy
      && !includesAny(slide.visual, dataDisplayTerms)
    ) {
      const message = `${label}: appears data-heavy but visual does not name a chart/table/KPI/dashboard data display`;
      if (quantitativeTokenCount >= 2) issues.push(message);
      else warnings.push(message);
    }

    const quantitativeSummary = numberTokens(message).length >= 2
      && includesAny(slide.visual, dataDisplayTerms);
    if (
      !quantitativeSummary
      && includesAny(message, [" and ", "；", ";", "、"])
      && wordLikeLength(message) > 60
    ) {
      warnings.push(`${label}: message may contain multiple claims; consider splitting`);
    }
  });

  const storyline = narrativeText(outline.storyline);
  if (slides.length >= 6 && wordLikeLength(storyline) < 20) {
    warnings.push("storyline is very short for a multi-slide deck; make the narrative arc explicit");
  }
  evidenceUsage.forEach(labels => {
    if (labels.length > 2) {
      warnings.push(
        `evidence is reused across ${labels.length} slides (${labels.join(", ")}); ` +
        "use distinct evidence or combine repetitive pages"
      );
    }
  });

  return {
    ok: issues.length === 0, issues, warnings, slideCount: slides.length, repairable,
    claim_strength_review: buildClaimStrengthReview(slides),
  };
}

const UNVERIFIED_PLACEHOLDER = "暂无可验证公开数据";

function slideLabel(index) {
  return `slide-${String(index + 1).padStart(2, "0")}`;
}

// Attention cues, not entailment tests: valid rules, translations and even negated
// promises can match. Keep exact copy and page evidence for the existing reviewer;
// never turn vocabulary mismatch into an error, repair or automatic rewrite.
function buildClaimStrengthReview(slides) {
  const signals = [
    ["necessity_or_exclusivity", /只有|仅当|唯有|必须|必要条件|才(?:能|可|会)|\b(?:only\s+(?:if|when|after)|must|required|prerequisite|necessary\s+condition)\b/i],
    ["sufficiency", /只要|足以|充分条件|即可|\b(?:sufficient|enough\s+(?:to|for))\b/i],
    ["certainty_or_unconditional", /保证|确保|必然|必定|一定|无条件|绝对|永远|\b(?:guarantee[sd]?|ensure[sd]?|always|never|inevitable|inevitably|unconditional(?:ly)?)\b/i],
  ];
  const review = [];
  slides.forEach((slide, index) => {
    if (!slide || typeof slide !== "object" || Array.isArray(slide)) return;
    const entries = [
      ...["title", "message", "visual"].map(field => ({ path: field, value: slide[field] })),
      ...(Array.isArray(slide.bullets)
        ? slide.bullets.map((value, bulletIndex) => ({ path: `bullets.${bulletIndex}`, value }))
        : []),
    ];
    for (const entry of entries) {
      if (typeof entry.value !== "string") continue;
      const found = signals.filter(([, pattern]) => pattern.test(entry.value)).map(([name]) => name);
      if (!found.length) continue;
      review.push({
        page: index + 1,
        path: `slides.${index}.${entry.path}`,
        text: entry.value,
        signals: found,
        evidence: (Array.isArray(slide.evidence) ? slide.evidence : [])
          .filter(item => typeof item === "string" && item.trim()),
      });
    }
  });
  return review;
}

// Groups repairable findings per slide with the original text and the slide's
// current evidence, so the model gets an actionable list instead of bare indexes.
function buildRepairChecklist(outline, repairable) {
  const slides = Array.isArray(outline.slides) ? outline.slides : [];
  const bySlide = new Map();
  (repairable || []).forEach(finding => {
    const slide = slides[finding.slide] || {};
    if (!bySlide.has(finding.slide)) {
      bySlide.set(finding.slide, {
        slide: slideLabel(finding.slide),
        title: text(slide.title),
        current_evidence: (Array.isArray(slide.evidence) ? slide.evidence : []).map(text).filter(Boolean),
        claims: [],
        evidence_without_url: [],
      });
    }
    const entry = bySlide.get(finding.slide);
    if (finding.kind === "missing_evidence") {
      entry.missing_evidence =
        "No evidence on a factual slide: add an evidence item with the exact page URL for its key " +
        `facts, or use ${UNVERIFIED_PLACEHOLDER} for a required fact it cannot support.`;
      return;
    }
    if (finding.kind === "evidence_url") {
      entry.evidence_without_url.push({
        path: `evidence.${finding.evidence}`,
        text: text((slide.evidence || [])[finding.evidence]),
      });
      return;
    }
    let claim = entry.claims.find(item => item.path === finding.path);
    if (!claim) {
      const [field, bulletIndex] = String(finding.path).split(".");
      const value = field === "bullets" ? (slide.bullets || [])[Number(bulletIndex)] : slide[field];
      claim = { path: finding.path, text: text(value), unsupported_numbers: [] };
      entry.claims.push(claim);
    }
    if (!claim.unsupported_numbers.includes(finding.token)) claim.unsupported_numbers.push(finding.token);
  });
  return Array.from(bySlide.values()).map(entry => {
    if (!entry.evidence_without_url.length) delete entry.evidence_without_url;
    if (!entry.claims.length) delete entry.claims;
    if (!entry.missing_evidence) delete entry.missing_evidence;
    return entry;
  });
}

const RESEARCH_HANDOFF_REPAIR_HINT =
  "Research handoff: use verified_facts[].id in evidence_ids (or copy the exact canonical item). " +
  "Do not substring-match rewritten claims, drop unmatched citations, or remove supported dates to pass. " +
  "Correct an unknown ID against the handoff; only declared entity aliases are accepted.";

const REPAIR_HOW_TO_FIX = [
  RESEARCH_HANDOFF_REPAIR_HINT,
  "Page already read: if a page you opened in this task states the figure/date, write that exact " +
    "figure/date into this slide's evidence item next to its page URL, e.g. " +
    "\"2013年加盟巴塞罗那 | FC Barcelona | https://...\". Every number in title/message/bullets must " +
    "appear literally in the same slide's evidence text; one fact per evidence item.",
  "Not sourced yet: web_search with a plain query (no site:), then web_extract the specific page " +
    "and cite that exact page URL. At most two targeted searches per claim; then stop searching.",
  "Cannot source it: reword the line without the number but keep its point (e.g. \"2009：桑托斯首秀\" -> " +
    `"桑托斯一线队首秀"), or use ${UNVERIFIED_PLACEHOLDER} for a required field. ` +
    "Never invent a URL or a figure.",
  "Calendar dates: use an unambiguous date form and a verified fact stating the same dated claim. " +
    "Distinguish event, publication and as-of dates; a publication timestamp alone does not establish " +
    "an event date. Do not bind unrelated metric facts merely to supply matching digits.",
  "Evidence without URL: replace it with the exact page URL you read (not a homepage), or delete it.",
  "No evidence on a factual slide: add an evidence item with the exact page URL for its key facts, or use " +
    `${UNVERIFIED_PLACEHOLDER} for a required fact it cannot support; qualitative pages that stay without evidence are listed as unverified.`,
  "Apply all items in one write_file of outline.json, then re-run the same prepare command.",
];

const HARD_ISSUE_HOW_TO_FIX = [
  RESEARCH_HANDOFF_REPAIR_HINT,
  "hard_requirements: edit the reported fields using a separate verbatim excerpt for each requirement.",
  "\"appears data-heavy but visual does not name a chart/table/KPI/dashboard data display\": rewrite " +
    "that slide's `visual` to name the display, e.g. \"KPI 卡片 + 折线图\", \"对比表格\", \"柱状图\", or " +
    "reduce the slide to fewer than two distinct figures.",
  "\"message duplicates title/another message\": make `message` a one-sentence claim, not the title.",
  "Missing top-level fields or wrong slide counts: add the field or adjust `slides` as the issue says.",
  "Apply the reported fixes together in outline.json, then re-run the same prepare command.",
];

const DATE_PREFIX_RE = /^\s*(?:截至|自|从|于|在|约)?\s*\d{4}(?:\s*[\/／-]\s*\d{2,4})?\s*(?:年|赛季|年度)?\s*(?:\d{1,2}\s*月)?\s*(?:\d{1,2}\s*日)?\s*(?:起|以来|时|初|底|末|中)?\s*(?:的)?\s*[：:，,、\-–—]?\s*/u;
const CLAUSE_SPLIT_RE = /([，,；;。：:]|\s[-–—|]\s)/u;

function meaningfulLength(value) {
  return Array.from(String(value || "").replace(/[\s\p{P}\p{S}]/gu, "")).length;
}

// Gentle degradation for one line: drop only the clauses (or leading date phrases)
// that carry unsupported numbers. Returns null when nothing meaningful survives.
// The result never keeps a number that the slide's evidence does not contain.
function trimUnsupportedNumbers(value, unsupported) {
  const parts = String(text(value)).split(CLAUSE_SPLIT_RE);
  const kept = [];
  for (let i = 0; i < parts.length; i += 2) {
    let clause = parts[i];
    if (unsupported(clause).length) {
      const stripped = clause.replace(DATE_PREFIX_RE, "");
      clause = stripped !== clause && !unsupported(stripped).length && meaningfulLength(stripped) >= 2
        ? stripped : "";
    }
    if (meaningfulLength(clause) === 0) {
      // "资料更新：2026年10月" — a label whose value was dropped means nothing on its own.
      const last = kept[kept.length - 1];
      if (last && last.index === i - 2 && /^[：:]$/u.test(parts[i - 1] || "")) kept.pop();
      continue;
    }
    kept.push({ index: i, delimiter: kept.length ? parts[i - 1] : "", clause: clause.trim() });
  }
  const result = kept.map(item => `${item.delimiter || ""}${item.clause}`).join("").trim();
  if (meaningfulLength(result) < 4 || unsupported(result).length) return null;
  return result;
}

// Removes unsupported number tokens (with their unit) from a title/message line.
function stripUnsupportedNumberTokens(value, unsupported) {
  let result = String(text(value));
  unsupported(result).forEach(token => {
    const bare = String(token).replace(/%$/, "");
    const pattern = new RegExp(`${bare.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")}\\s*(?:%|年度|赛季|年|月|日|号|次|个|万|亿)?`, "gu");
    result = result.replace(pattern, " ");
  });
  return result.replace(/\s{2,}/g, " ").replace(/^[\s：:，,、\-–—|]+|[\s：:，,、\-–—|]+$/gu, "").trim();
}

// Applies the automatic degradation: drop evidence without a source URL, strip
// unsupported numbers from title/message, and trim, remove or placeholder the bullets
// whose numbers the remaining evidence cannot back. mode: "gentle" (trim clauses),
// "strict" (remove bullets) or "placeholder" (replace in place, keeps bullet counts).
function degradeUnsupportedClaims(outline, { mode = "gentle" } = {}) {
  const degraded = [];
  const unverifiedClaims = [];
  (outline.slides || []).forEach((slide, index) => {
    const label = slideLabel(index);
    let discardedEvidence = false;
    if (Array.isArray(slide.evidence)) {
      const kept = slide.evidence.filter(item => {
        if (!text(item) || hasHttpUrl(item)) return true;
        degraded.push({ slide: label, action: "dropped_evidence_without_url", value: text(item) });
        discardedEvidence = true;
        return false;
      });
      slide.evidence = kept;
    }
    if (discardedEvidence && !slide.evidence.length) {
      unverifiedClaims.push({
        slide: label, path: "evidence",
        note: "evidence without a page URL was discarded; the claims on this slide are unverified",
      });
    }
    if (!(slide.evidence || []).length && !isClosingSlide(slide) && !isStructuralEvidenceExemptSlide(slide, index)
      && !discardedEvidence
      && !UNAVAILABLE_FACT_PLACEHOLDER_RE.test([slide.title, slide.message, ...(slide.bullets || [])].map(text).join(" "))) {
      unverifiedClaims.push({ slide: label, path: "evidence", note: "no evidence on a factual slide; its claims are unverified" });
    }
    const evidenceNumbers = new Set(numberTokens((slide.evidence || []).join(" ")));
    const unsupported = value => numberTokens(value).filter(token => !evidenceNumbers.has(token));
    ["title", "message"].forEach(field => {
      const tokens = unsupported(slide[field]);
      if (!tokens.length) return;
      const claim = { slide: label, path: field, numbers: tokens };
      const stripped = stripUnsupportedNumberTokens(slide[field], unsupported);
      const fallback = field === "title" ? "概览" : UNVERIFIED_PLACEHOLDER;
      const next = meaningfulLength(stripped) >= 2 && !unsupported(stripped).length ? stripped : fallback;
      claim.kept_as = next;
      slide[field] = next;
      degraded.push({ slide: label, action: `stripped_unsupported_numbers_from_${field}` });
      unverifiedClaims.push(claim);
    });
    if (Array.isArray(slide.bullets)) {
      slide.bullets.forEach((bullet, bulletIndex) => {
        const tokens = unsupported(bullet);
        if (tokens.length) {
          unverifiedClaims.push({ slide: label, path: `bullets.${bulletIndex}`, numbers: tokens, bullet: text(bullet) });
        }
      });
      const keep = [];
      let trimmed = 0;
      let placeholdered = 0;
      slide.bullets.forEach((bullet, bulletIndex) => {
        if (unsupported(bullet).length === 0) {
          keep.push(bullet);
          return;
        }
        if (mode === "placeholder") {
          keep.push(UNVERIFIED_PLACEHOLDER);
          placeholdered += 1;
          return;
        }
        const rewritten = mode === "gentle" ? trimUnsupportedNumbers(bullet, unsupported) : null;
        if (rewritten) {
          keep.push(rewritten);
          trimmed += 1;
          const claim = unverifiedClaims.find(item => item.slide === label && item.path === `bullets.${bulletIndex}`);
          if (claim) claim.kept_as = rewritten;
        }
      });
      if (trimmed > 0) degraded.push({ slide: label, action: "trimmed_unsupported_numbers", count: trimmed });
      if (placeholdered > 0) degraded.push({ slide: label, action: "replaced_bullets_with_placeholder", count: placeholdered });
      const removed = slide.bullets.length - keep.length;
      if (removed > 0) {
        if (keep.length === 0) keep.push(UNVERIFIED_PLACEHOLDER);
        degraded.push({
          slide: label,
          action: keep.length === 1 && keep[0] === UNVERIFIED_PLACEHOLDER
            ? "replaced_bullets_with_placeholder" : "removed_unsupported_bullets",
          count: removed,
        });
      }
      if (removed > 0 || trimmed > 0 || placeholdered > 0) slide.bullets = keep;
    }
  });
  return { degraded, unverifiedClaims };
}

// Keep the least destructive reduction that adds no structural failures. Existing
// hard errors remain visible for fallback; deleting more copy cannot repair them.
// Preserve the first original as a backup and return the actual remaining failures.
const dedupe = items => Array.from(new Map(items.map(item => [JSON.stringify(item), item])).values());

function applyDegrade(outline, resolved, opts, attempt, previous) {
  const backup = path.join(path.dirname(resolved), "qa", "outline.before_degrade.json");
  const originalIssues = new Set(validate(outline, opts).issues);
  let chosen = null;
  for (const mode of ["gentle", "strict", "placeholder"]) {
    const working = JSON.parse(JSON.stringify(outline));
    const { degraded, unverifiedClaims } = degradeUnsupportedClaims(working, { mode });
    const recheck = validate(working, opts);
    chosen = { working, degraded, unverifiedClaims, recheck, mode };
    // Existing entity/reference errors cannot be fixed by deleting more copy.
    // Escalate only when this reduction introduces a new structural failure.
    if (recheck.ok || !recheck.issues.some(issue => !originalIssues.has(issue))) break;
  }
  fs.mkdirSync(path.dirname(backup), { recursive: true });
  if (!fs.existsSync(backup)) fs.writeFileSync(backup, `${JSON.stringify(outline, null, 2)}\n`);
  fs.writeFileSync(resolved, `${JSON.stringify(chosen.working, null, 2)}\n`);
  const prior = previous && previous.auto_degraded ? previous : {};
  return {
    // Whatever is left is disclosed through unverified_claims; nothing remains to repair.
    result: { ...chosen.recheck, repairable: [] },
    state: {
      attempt,
      auto_degraded: true,
      ...(chosen.recheck.ok ? {} : { degraded_unvalidated: true }),
      degraded: dedupe([...(prior.degraded || []), ...chosen.degraded]),
      unverified_claims: dedupe([...(prior.unverified_claims || []), ...chosen.unverifiedClaims]),
      backup,
    },
  };
}

function readPreviousReport(reportPath) {
  if (!reportPath) return null;
  try {
    return JSON.parse(fs.readFileSync(resolveArtifactPath(reportPath), "utf8"));
  } catch (_error) {
    return null;
  }
}

function strictResearchEnabled(opts) {
  return !opts.noStrictResearch && process.env.BOX_AGENT_PPT_STRICT_RESEARCH !== "0";
}

function main() {
  const opts = parseArgs(process.argv.slice(2));
  const sourceBinding = runtimeSourceBinding();
  opts.sourceText = sourceBinding.available ? sourceBinding.source_text : "";
  const pageCountContract = sourceBinding.available
    ? explicitPageCountContract(sourceBinding.source_text)
    : null;
  if (pageCountContract) {
    if (!opts.minSlidesExplicit) opts.minSlides = pageCountContract.minimum;
    if (!opts.maxSlidesExplicit) opts.maxSlides = pageCountContract.maximum;
  }
  opts.maxSlides = Math.min(opts.maxSlides, 40);
  opts.verifiedResearch = readPresentationHandoff(opts.researchHandoff);
  const { outline, resolved } = readOutline(opts.outlinePath);
  const evidenceBinding = bindEvidenceReferences(outline, opts.verifiedResearch);
  opts.evidenceBindingIssues = evidenceBinding.issues;
  opts.unresolvedEvidenceSlides = new Set(evidenceBinding.unresolvedSlides);
  if (opts.repairFlow && evidenceBinding.changed) {
    fs.writeFileSync(resolved, `${JSON.stringify(outline, null, 2)}\n`);
  }
  const diagnosticOutline = evidenceBinding.diagnosticOutline || outline;
  let result = validate(diagnosticOutline, opts);
  // One reference correction and one content correction; persist both budgets
  // through clean checks and terminal failures so regressions cannot restart them.
  const repairableCount = (result.repairable || []).length;
  const previous = readPreviousReport(opts.report);
  const attempt = previous && previous.repair_required ? (previous.attempt || 1) + 1 : 1;
  const hasPhaseBudget = previous && typeof previous === "object"
    && ("reference_repair_used" in previous || "content_repair_used" in previous);
  const repairBudget = {
    reference_repair_used: previous?.reference_repair_used === true,
    content_repair_used: previous?.content_repair_used === true
      || (!hasPhaseBudget && previous?.repair_required === true),
  };
  let repairState = {};
  if (!opts.repairFlow && previous && previous.repair_required) {
    // Standalone check: keep the pending repair round intact for the next prepare.
    repairState = {
      repair_required: previous.repair_required,
      repair_round: previous.repair_round,
      attempt: previous.attempt,
      repair_instructions: previous.repair_instructions,
      repair_how_to_fix: previous.repair_how_to_fix,
      // Reflect the outline as it is now, so a mid-repair check shows what is still open.
      repair_hard_issues: result.issues,
      repair_checklist: buildRepairChecklist(diagnosticOutline, result.repairable),
    };
  } else if (opts.repairFlow && previous && previous.auto_degraded && repairableCount > 0
    && strictResearchEnabled(opts) && !evidenceBinding.issues.length) {
    // Degraded once already, then the outline was edited again: degrade what is new and
    // recompute the disclosure for the current content (merged and deduplicated with the
    // earlier one, so repeated prepares are idempotent); never open another repair round.
    const applied = applyDegrade(outline, resolved, opts, previous.attempt || attempt, previous);
    result = applied.result;
    repairState = applied.state;
  } else if (previous && previous.auto_degraded) {
    // Keep the disclosure on standalone checks and clean follow-up prepares.
    repairState = {
      attempt: previous.attempt,
      auto_degraded: true,
      ...(previous.degraded_unvalidated ? { degraded_unvalidated: true } : {}),
      degraded: previous.degraded,
      unverified_claims: previous.unverified_claims,
      backup: previous.backup,
    };
  } else if (opts.repairFlow && evidenceBinding.issues.length) {
    if (!repairBudget.reference_repair_used) {
      repairBudget.reference_repair_used = true;
      repairState = {
        repair_required: true,
        repair_round: "references",
        attempt,
        repair_instructions:
          "Resolve the reported fact IDs against the research handoff. The input has not been rewritten. " +
          "Independent content issues from valid references are also listed; correct those where possible. " +
          "Numeric support on unresolved-reference slides is deferred, not evidence that the facts are unavailable.",
        repair_hard_issues: result.issues,
        repair_how_to_fix: HARD_ISSUE_HOW_TO_FIX,
        repair_checklist: buildRepairChecklist(diagnosticOutline, result.repairable || []),
      };
    }
  } else if (opts.repairFlow && !result.ok && !repairBudget.content_repair_used) {
    repairBudget.content_repair_used = true;
    repairState = {
      repair_required: true,
      repair_round: "hard_issues",
      attempt,
      repair_instructions:
        `Outline has ${result.issues.length} structural issue(s) that block the designed layout ` +
        "(see repair_hard_issues). Fix every one in outline.json now, then re-run the same prepare command. " +
        "Left unfixed, content may be omitted and the result is an unverified neutral draft.",
      repair_hard_issues: result.issues,
      repair_how_to_fix: HARD_ISSUE_HOW_TO_FIX,
      repair_checklist: buildRepairChecklist(diagnosticOutline, result.repairable || []),
    };
  } else if (opts.repairFlow && strictResearchEnabled(opts) && !result.ok && repairableCount > 0
    && !evidenceBinding.issues.length) {
    // Second hard-issue round: the fallback delivery follows, so never ship unsupported claims.
    const applied = applyDegrade(outline, resolved, opts, attempt, previous);
    result = applied.result;
    repairState = { ...applied.state, degraded_with_hard_issues: true };
  } else if (opts.repairFlow && strictResearchEnabled(opts) && result.ok && repairableCount > 0) {
    if (!repairBudget.content_repair_used) {
      repairBudget.content_repair_used = true;
      const checklist = buildRepairChecklist(diagnosticOutline, result.repairable);
      const claimCount = checklist.reduce((sum, entry) =>
        sum + (entry.claims || []).length + (entry.evidence_without_url || []).length
        + (entry.missing_evidence ? 1 : 0), 0);
      repairState = {
        repair_required: true,
        repair_round: "content",
        attempt,
        repair_instructions:
          `Outline is not ready for design: ${claimCount} item(s) on ${checklist.length} slide(s) ` +
          "state numbers/dates that the slide's own evidence does not contain, cite evidence " +
          "without a page URL, or carry factual claims with no evidence (see repair_checklist). Fix every item in outline.json now, then re-run " +
          "the same prepare command. Items left unfixed are cut from the slides before design: " +
          "the unsupported numbers and the clauses or bullets carrying them are deleted, so those " +
          `slides come out shorter, vaguer, or only show ${UNVERIFIED_PLACEHOLDER}. ` +
          "Re-running prepare without editing outline.json does not fix anything.",
        repair_how_to_fix: REPAIR_HOW_TO_FIX,
        repair_checklist: checklist,
      };
    } else {
      const applied = applyDegrade(outline, resolved, opts, attempt, previous);
      result = applied.result;
      repairState = applied.state;
    }
  }
  const output = {
    ...repairBudget,
    ...repairState,
    ...result,
    validation_stage: evidenceBinding.issues.length ? "references" : "content",
    ...(evidenceBinding.unresolvedSlides.length ? {
      deferred_evidence_checks: evidenceBinding.unresolvedSlides.map(slideLabel),
    } : {}),
    outline: resolved,
    researchHandoff: opts.verifiedResearch ? opts.verifiedResearch.resolved : null,
    ...(evidenceBinding.changed ? { evidence_resolved: true } : {}),
    pageCountContract,
  };
  const outputText = JSON.stringify(output, null, 2);
  if (opts.report) {
    const reportPath = resolveArtifactPath(opts.report);
    fs.mkdirSync(path.dirname(reportPath), { recursive: true });
    fs.writeFileSync(reportPath, `${outputText}\n`);
  }
  console.log(outputText);
  if (!result.ok) process.exit(1);
}

try {
  main();
} catch (error) {
  console.error(error && error.stack ? error.stack : String(error));
  process.exit(1);
}
