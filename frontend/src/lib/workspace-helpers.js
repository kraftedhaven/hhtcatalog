/**
 * Pure helper functions for the HHT Inventory Workspace.
 * Kept flat, small, and data-driven for high code health and direct unit testing.
 */

export const INSUFFICIENT_MARKET_MESSAGE =
    'Insufficient market evidence \u2014 seller confirmation required.';

const EMPTY_NUM_INPUTS = new Set([null, undefined, '']);

function asObject(val) {
    if (!val || typeof val !== 'object') return null;
    return val;
}

function readProp(obj, key) {
    const target = asObject(obj);
    return target ? target[key] : undefined;
}

function readNestedProp(obj, k1, k2) {
    return readProp(readProp(obj, k1), k2);
}

export function toPositiveNumber(val) {
    if (EMPTY_NUM_INPUTS.has(val)) return null;
    const n = Number(val);
    if (!Number.isFinite(n)) return null;
    if (n <= 0) return null;
    return Number(n.toFixed(2));
}

function firstPositiveNumber(candidates) {
    for (const candidate of candidates) {
        const parsed = toPositiveNumber(candidate);
        if (parsed !== null) return parsed;
    }
    return null;
}

function firstPresentObject(candidates) {
    for (const candidate of candidates) {
        const obj = asObject(candidate);
        if (obj) return obj;
    }
    return null;
}

function firstNonEmptyString(candidates) {
    for (const candidate of candidates) {
        if (typeof candidate === 'string' && candidate.trim()) return candidate;
    }
    return '';
}

export function getPriceTiers(item) {
    const obj = asObject(item);
    if (!obj) {
        return { quickSale: null, balanced: null, premium: null, hasMarketTiers: false };
    }
    const opts = asObject(obj.pricingOptions) || {};
    const legacy = asObject(obj.pricingTiers) || {};
    const quickSale = firstPositiveNumber([
        readNestedProp(opts, 'quick_sale', 'price'),
        obj.quickSalePrice,
        readNestedProp(legacy, 'quickSale', 'price'),
        readNestedProp(opts, 'quickSale', 'price'),
    ]);
    const balanced = firstPositiveNumber([
        readNestedProp(opts, 'balanced', 'price'),
        obj.balancedPrice,
        readNestedProp(legacy, 'balanced', 'price'),
    ]);
    const premium = firstPositiveNumber([
        readNestedProp(opts, 'premium', 'price'),
        obj.premiumPrice,
        readNestedProp(legacy, 'premium', 'price'),
    ]);
    return {
        quickSale,
        balanced,
        premium,
        quickMeta: firstPresentObject([opts.quick_sale, legacy.quickSale]),
        balancedMeta: firstPresentObject([opts.balanced, legacy.balanced]),
        premiumMeta: firstPresentObject([opts.premium, legacy.premium]),
        hasMarketTiers: firstPositiveNumber([quickSale, balanced, premium]) !== null,
    };
}

function normalizeStringCandidate(key, cand) {
    if (!cand.trim()) return null;
    return {
        key,
        title: cand,
        length: cand.length,
        score: null,
        strategyLabel: '',
        isFallback: false,
        reason: '',
    };
}

function normalizeObjectCandidate(key, cand) {
    if (!cand.title) return null;
    const title = String(cand.title);
    return {
        key,
        title,
        length: Number(cand.length || title.length),
        score: cand.score ?? null,
        strategyLabel: cand.strategyLabel || '',
        isFallback: Boolean(cand.isFallback),
        reason: cand.reason || '',
    };
}

function normalizeCandidateEntry(key, cand) {
    if (typeof cand === 'string') return normalizeStringCandidate(key, cand);
    const obj = asObject(cand);
    return obj ? normalizeObjectCandidate(key, obj) : null;
}

export function getTitleCandidateEntries(item) {
    const raw = readProp(item, 'titleCandidates');
    const obj = asObject(raw);
    if (!obj) return [];
    const pairs = Array.isArray(obj)
        ? obj.map((entry, idx) => [readProp(entry, 'key') || `option_${idx + 1}`, entry])
        : Object.entries(obj);
    return pairs.map(([key, cand]) => normalizeCandidateEntry(key, cand)).filter(Boolean);
}

function extractSoldEvidence(listing, sold) {
    const empty = { soldCount: 0, soldPrice: null, soldLow: null, soldHigh: null };
    if (readProp(sold, 'status') !== 'ok') return empty;
    const count = toPositiveNumber(sold.sampleSize);
    if (count === null) return empty;
    const median = firstPositiveNumber([sold.medianSoldPrice, listing.soldPrice]);
    if (median === null) return empty;
    return {
        soldCount: Math.trunc(count),
        soldPrice: median,
        soldLow: firstPositiveNumber([sold.lowSoldPrice]) ?? median,
        soldHigh: firstPositiveNumber([sold.highSoldPrice]) ?? median,
    };
}

function extractActiveEvidence(active) {
    const empty = { activeCount: 0, activePrice: null, activeLow: null, activeHigh: null };
    const obj = asObject(active);
    if (!obj) return empty;
    const activeCount = toPositiveNumber(obj.sampleSize);
    if (activeCount === null) return empty;
    const activePrice = toPositiveNumber(obj.medianActivePrice);
    if (activePrice === null) return empty;
    return {
        activeCount: Math.trunc(activeCount),
        activePrice,
        activeLow: firstPositiveNumber([obj.lowActivePrice]) ?? activePrice,
        activeHigh: firstPositiveNumber([obj.highActivePrice]) ?? activePrice,
    };
}

function isInsufficientMarket(listing, pricingRec, hasMarketEvidence) {
    if (listing.insufficientMarketEvidence) return true;
    if (pricingRec.insufficientMarketEvidence) return true;
    return !hasMarketEvidence;
}

export function getMarketPricingEvidence(item) {
    const listing = asObject(readProp(item, 'listing')) || {};
    const pricingRec = asObject(listing.pricingRecommendation) || {};
    const soldSource = firstPresentObject([listing.soldPricing, listing.soldComparableSummary]) || {};
    const soldEv = extractSoldEvidence(listing, soldSource);
    const activeEv = extractActiveEvidence(listing.activeListingEstimate);
    const hasMarketEvidence = soldEv.soldCount > 0 || activeEv.activeCount > 0;
    const insufficient = isInsufficientMarket(listing, pricingRec, hasMarketEvidence);
    const fallbackMessage = insufficient ? INSUFFICIENT_MARKET_MESSAGE : '';

    return {
        ...soldEv,
        ...activeEv,
        aiEstimatedPrice: toPositiveNumber(listing.aiEstimatedPrice),
        hasMarketEvidence,
        insufficient,
        marketMessage: firstNonEmptyString([listing.marketMessage, pricingRec.marketMessage, fallbackMessage]),
        pricingSource: firstNonEmptyString([listing.pricingSource, pricingRec.pricingSource]),
        pricingStrategy: firstNonEmptyString([listing.pricingStrategy, pricingRec.pricingStrategy]),
        pricingConfidence: firstNonEmptyString([pricingRec.pricingConfidence]),
        dataFreshness: firstNonEmptyString([
            pricingRec.dataFreshness,
            readNestedProp(listing, 'commerceAgent', 'evidenceTimestamp'),
        ]),
        demand: asObject(listing.demandMetrics) || {},
    };
}

const PROVENANCE_STYLES = {
    observed_photo_fact: {
        category: 'observed_photo_fact',
        label: 'Observed Photo Fact',
        shortLabel: 'Observed Fact',
        badgeClass: 'prov-observed_photo_fact',
    },
    photo_evidence: {
        category: 'observed_photo_fact',
        label: 'Observed Photo Fact',
        shortLabel: 'Observed Fact',
        badgeClass: 'prov-observed_photo_fact',
    },
    market_sold_comp: {
        category: 'market_evidence',
        label: 'Market Evidence (Sold Comps)',
        shortLabel: 'Sold Comps',
        badgeClass: 'prov-market_sold_comp',
    },
    exact_used_sold: {
        category: 'market_evidence',
        label: 'Market Evidence (Sold Comps)',
        shortLabel: 'Sold Comps',
        badgeClass: 'prov-market_sold_comp',
    },
    similar_used_sold: {
        category: 'market_evidence',
        label: 'Market Evidence (Sold Comps)',
        shortLabel: 'Sold Comps',
        badgeClass: 'prov-market_sold_comp',
    },
    market_active_comp: {
        category: 'market_evidence',
        label: 'Market Evidence (Active Comps)',
        shortLabel: 'Active Comps',
        badgeClass: 'prov-market_active_comp',
    },
    active_comparable: {
        category: 'market_evidence',
        label: 'Market Evidence (Active Comps)',
        shortLabel: 'Active Comps',
        badgeClass: 'prov-market_active_comp',
    },
    demand_signal: {
        category: 'market_evidence',
        label: 'Market Demand Signal',
        shortLabel: 'Demand Signal',
        badgeClass: 'prov-demand_signal',
    },
    fallback_estimate: {
        category: 'fallback_estimate',
        label: 'AI Fallback Estimate',
        shortLabel: 'AI Fallback',
        badgeClass: 'prov-fallback_estimate',
    },
    ai_estimate: {
        category: 'fallback_estimate',
        label: 'AI Fallback Estimate',
        shortLabel: 'AI Fallback',
        badgeClass: 'prov-fallback_estimate',
    },
};

const DEFAULT_AI_INFERENCE_STYLE = {
    category: 'ai_inference',
    label: 'AI Inference',
    shortLabel: 'AI Inference',
    badgeClass: 'prov-ai_inference',
};

const MISSING_PROV_STYLE = {
    category: 'missing',
    label: 'Missing — Needs Input',
    shortLabel: 'Missing',
    badgeClass: 'prov-missing',
};

function isUnclassifiedProv(prov) {
    const obj = asObject(prov);
    if (!obj) return true;
    return obj.source === 'missing';
}

function isSellerProv(prov) {
    if (prov.source === 'seller_input') return true;
    return prov.sellerConfirmed === true;
}

export function formatProvenanceClassification(prov, fieldVal = '') {
    if (isUnclassifiedProv(prov)) {
        const hasText = typeof fieldVal === 'string' ? Boolean(fieldVal.trim()) : Boolean(fieldVal);
        return hasText ? DEFAULT_AI_INFERENCE_STYLE : MISSING_PROV_STYLE;
    }
    if (isSellerProv(prov)) {
        return {
            category: 'seller_input',
            label: prov.sellerConfirmed ? 'Seller Confirmed' : 'Seller Input',
            shortLabel: 'Seller Input',
            badgeClass: 'prov-seller_input',
        };
    }
    return PROVENANCE_STYLES[prov.source] || DEFAULT_AI_INFERENCE_STYLE;
}

function confirmProvenanceKeys(mergedProvenance, keys) {
    for (const key of keys) {
        const base = asObject(mergedProvenance[key]) || { source: 'seller_input', confidence: 'high' };
        mergedProvenance[key] = { ...base, sellerConfirmed: true };
    }
    return true;
}

function applyTitleCandidatePatch(incoming, mergedListing, key) {
    const title = readNestedProp(incoming.titleCandidates, key, 'title');
    if (title) mergedListing.title = title;
}

function applyPricingOptionPatch(incoming, mergedListing, key) {
    const price = readNestedProp(incoming.pricingOptions, key, 'price');
    if (price) mergedListing.price = String(price);
}

function applyConfirmationPatch(mergedProvenance, field, value) {
    if (field === 'confirmField') {
        return confirmProvenanceKeys(mergedProvenance, value ? [String(value)] : []);
    }
    if (field === 'confirmAll') {
        return confirmProvenanceKeys(mergedProvenance, value === true ? Object.keys(mergedProvenance) : []);
    }
    return false;
}

function applySelectionPatch(incoming, mergedListing, field, value) {
    if (field === 'selectedTitleCandidate') {
        applyTitleCandidatePatch(incoming, mergedListing, value);
        return true;
    }
    if (field === 'selectedPricingOption') {
        applyPricingOptionPatch(incoming, mergedListing, value);
        return true;
    }
    return false;
}

function applySinglePatchField(ctx, field, value) {
    if (applyConfirmationPatch(ctx.mergedProvenance, field, value)) return;
    if (applySelectionPatch(ctx.incoming, ctx.mergedListing, field, value)) return;

    const existingListing = asObject(readProp(ctx.existing, 'listing'));
    const hasLocalValue = existingListing ? field in existingListing : false;
    ctx.mergedListing[field] = hasLocalValue ? existingListing[field] : value;
}

function mergeSinglePolledItem(incoming, existing, patch) {
    const patchObj = asObject(patch);
    if (!patchObj || Object.keys(patchObj).length === 0) return incoming;

    const mergedListing = { ...(incoming.listing || {}) };
    const mergedProvenance = { ...(incoming.provenance || {}) };
    const ctx = { incoming, existing, mergedListing, mergedProvenance };
    for (const [field, value] of Object.entries(patchObj)) {
        applySinglePatchField(ctx, field, value);
    }
    return { ...incoming, listing: mergedListing, provenance: mergedProvenance };
}

function toPatchMap(source) {
    if (source instanceof Map) return source;
    return new Map(Object.entries(source || {}));
}

export function combinePatchMaps(inflightPatches, pendingPatches) {
    const combined = new Map();
    for (const [itemId, patch] of toPatchMap(inflightPatches).entries()) {
        combined.set(itemId, { ...patch });
    }
    for (const [itemId, patch] of toPatchMap(pendingPatches).entries()) {
        combined.set(itemId, { ...(combined.get(itemId) || {}), ...patch });
    }
    return combined;
}

export function mergePolledItemsWithPending(serverItems, currentItems, pendingPatches) {
    const patchMap = toPatchMap(pendingPatches);
    const currentById = new Map((currentItems || []).map((it) => [it.id, it]));
    return (serverItems || []).map((incoming) =>
        mergeSinglePolledItem(incoming, currentById.get(incoming.id), patchMap.get(incoming.id)),
    );
}

function isValidWorkspaceItem(candidate) {
    const obj = asObject(candidate);
    return obj ? typeof obj.id === 'string' : false;
}

function isMissingText(val) {
    return !String(val || '').trim();
}

function isMissingSize(val) {
    const sizeText = String(val || '').trim();
    return !sizeText || sizeText === 'Not visible';
}

const MISSING_FIELD_CHECKS = [
    ['inspector-title-input', (l) => isMissingText(l.title)],
    ['inspector-price-input', (l) => toPositiveNumber(l.price) === null],
    ['inspector-category-input', (l) => isMissingText(l.cat)],
    ['inspector-size-input', (l) => isMissingSize(l.size)],
];

function firstMissingFieldId(item) {
    const l = asObject(readProp(item, 'listing')) || {};
    for (const [fieldId, isMissing] of MISSING_FIELD_CHECKS) {
        if (isMissing(l)) return fieldId;
    }
    return readProp(item, 'workflowStatus') === 'needs_review' ? 'inspector-title-input' : '';
}

export function findFirstMissingFieldTarget(items, preferredItem = null) {
    const itemList = items || [];
    const validPreferred = isValidWorkspaceItem(preferredItem) ? preferredItem : null;
    const candidates = validPreferred
        ? [validPreferred, ...itemList.filter((it) => it.id !== validPreferred.id)]
        : itemList;

    for (const it of candidates) {
        const fieldId = firstMissingFieldId(it);
        if (fieldId) return { item: it, fieldId };
    }
    return candidates[0] ? { item: candidates[0], fieldId: 'inspector-title-input' } : null;
}

const SOURCE_TYPE_LABELS = {
    tag_text: 'Tag',
    condition_photo: 'Flaw photo',
    measurement: 'Measurement',
    observed_visual: 'Photo',
    inferred: 'AI',
};

const FIELD_DISPLAY_LABELS = {
    brand: 'Brand',
    model: 'Model',
    size: 'Size',
    color: 'Color',
    dept: 'Department',
    type: 'Type',
    style: 'Style',
    theme: 'Theme',
    mat: 'Material',
    pat: 'Pattern',
    slv: 'Sleeve Length',
    nk: 'Neckline',
    sea: 'Season',
    occ: 'Occasion',
    st: 'Size Type',
    vin: 'Vintage',
    madeIn: 'Made In',
    serialNumber: 'RN / Style / Serial',
    measurements: 'Measurements',
    cnote: 'Condition Notes',
    condition: 'Condition',
    cid: 'Condition',
    cat: 'Category',
    categoryName: 'Category',
    labelOcr: 'Label OCR',
    desc: 'Description',
    title: 'Title',
    price: 'Price',
};

const FIELD_ALIAS_GROUPS = {
    cat: ['cat', 'categoryName'],
    categoryName: ['cat', 'categoryName'],
    cid: ['cid', 'condition'],
    condition: ['cid', 'condition'],
};

function resolvePhotoIndex(obj, photoList) {
    const rawIdx = Number(readProp(obj, 'sourcePhotoIndex') ?? readProp(obj, 'photoIndex'));
    if (Number.isInteger(rawIdx) && rawIdx > 0) return rawIdx;
    const pid = String(readProp(obj, 'sourcePhotoId') || '').trim();
    if (!pid || !photoList.length) return null;
    const found = photoList.findIndex((p) => String(readProp(p, 'id') || '') === pid);
    return found >= 0 ? found + 1 : null;
}

function resolvePhotoFilename(obj, idx, photoList) {
    const direct = String(readProp(obj, 'sourcePhotoFilename') || '').trim();
    if (direct) return direct;
    if (idx && photoList[idx - 1]) {
        return String(readProp(photoList[idx - 1], 'originalFilename') || '').trim();
    }
    return '';
}

export function formatPhotoSourceLabel(entry, photos = []) {
    const obj = asObject(entry);
    if (!obj) return '';
    const photoList = Array.isArray(photos) ? photos : [];
    const idx = resolvePhotoIndex(obj, photoList);
    if (!idx) return '';
    const sourceType = String(readProp(obj, 'sourceType') || '').trim();
    const prefix = SOURCE_TYPE_LABELS[sourceType] || '';
    const filename = resolvePhotoFilename(obj, idx, photoList);
    const photoRef = filename ? `Photo #${idx} (${filename})` : `Photo #${idx}`;
    return prefix && prefix !== 'Photo' ? `${prefix} · ${photoRef}` : photoRef;
}

export function isFieldUncertain(provEntry) {
    const obj = asObject(provEntry);
    if (!obj || obj.sellerConfirmed === true) return false;
    if (obj.source === 'missing') return false;
    return (
        obj.uncertain === true ||
        obj.needsConfirmation === true ||
        obj.source === 'Needs review' ||
        obj.confidence === 'low'
    );
}

function buildPhotoRefFields(entry, photos) {
    const photoList = Array.isArray(photos) ? photos : [];
    const obj = asObject(entry) || {};
    const sourcePhotoIndex = resolvePhotoIndex(obj, photoList);
    const sourcePhotoId = String(readProp(obj, 'sourcePhotoId') || '').trim();
    const sourcePhotoFilename = resolvePhotoFilename(obj, sourcePhotoIndex, photoList);
    return {
        sourcePhotoIndex,
        sourcePhotoId,
        sourcePhotoFilename,
        photoLabel: formatPhotoSourceLabel(
            { ...obj, sourcePhotoIndex, sourcePhotoId, sourcePhotoFilename },
            photoList,
        ),
    };
}

export function getPhotoTagReadings(item) {
    const listing = asObject(readProp(item, 'listing')) || {};
    const photos = Array.isArray(readProp(item, 'photos')) ? item.photos : [];
    const rawTags = Array.isArray(listing.tagReadings) ? listing.tagReadings : [];
    if (rawTags.length > 0) {
        return rawTags
            .filter((entry) => asObject(entry) && String(entry.rawText || '').trim())
            .map((entry) => ({
                tagType: String(entry.tagType || 'label').trim(),
                rawText: String(entry.rawText || '').trim(),
                extractedFields: asObject(entry.extractedFields) || {},
                readability: String(entry.readability || 'clear').trim(),
                confidence: String(entry.confidence || 'medium').trim(),
                uncertain: Boolean(entry.uncertain),
                ...buildPhotoRefFields({ ...entry, sourceType: 'tag_text' }, photos),
            }));
    }
    const fallbackTags = Array.isArray(listing.auditTagText) ? listing.auditTagText : [];
    return fallbackTags
        .map((raw) => String(raw || '').trim())
        .filter(Boolean)
        .map((rawText) => ({
            tagType: 'label',
            rawText,
            extractedFields: {},
            readability: 'partial',
            confidence: 'medium',
            uncertain: false,
            sourcePhotoIndex: null,
            sourcePhotoId: '',
            sourcePhotoFilename: '',
            photoLabel: '',
        }));
}

export function getVisibleConditionIssues(item) {
    const listing = asObject(readProp(item, 'listing')) || {};
    const photos = Array.isArray(readProp(item, 'photos')) ? item.photos : [];
    const rawIssues = Array.isArray(listing.conditionIssues) ? listing.conditionIssues : [];
    if (rawIssues.length > 0) {
        return rawIssues
            .filter((entry) => asObject(entry) && String(entry.issue || '').trim())
            .map((entry) => ({
                issue: String(entry.issue || '').trim(),
                category: String(entry.category || 'wear').trim(),
                location: String(entry.location || '').trim(),
                severity: String(entry.severity || 'minor').trim(),
                confidence: String(entry.confidence || 'medium').trim(),
                uncertain: Boolean(entry.uncertain),
                evidence: String(entry.evidence || '').trim(),
                ...buildPhotoRefFields({ ...entry, sourceType: 'condition_photo' }, photos),
            }));
    }
    const fallbackFlaws = Array.isArray(listing.auditVisibleFlaws) ? listing.auditVisibleFlaws : [];
    return fallbackFlaws
        .map((raw) => String(raw || '').trim())
        .filter(Boolean)
        .map((issue) => ({
            issue,
            category: 'wear',
            location: '',
            severity: 'minor',
            confidence: 'medium',
            uncertain: false,
            evidence: issue,
            sourcePhotoIndex: null,
            sourcePhotoId: '',
            sourcePhotoFilename: '',
            photoLabel: '',
        }));
}

const FIELD_REVIEW_TARGETS = {
    title: 'review-title',
    price: 'review-price',
    cat: 'review-category',
    categoryName: 'review-category',
    cid: 'review-condition',
    condition: 'review-condition',
    cnote: 'review-condition-note',
    desc: 'review-description',
    brand: 'review-aspect-brand',
    model: 'review-aspect-model',
    size: 'review-aspect-size',
    color: 'review-aspect-color',
    dept: 'review-aspect-department',
    type: 'review-aspect-type',
    style: 'review-aspect-style',
    theme: 'review-aspect-theme',
    mat: 'review-aspect-material',
    pat: 'review-aspect-pattern',
    slv: 'review-aspect-sleeve-length',
    nk: 'review-aspect-neckline',
    sea: 'review-aspect-season',
    occ: 'review-aspect-occasion',
    st: 'review-aspect-size-type',
    vin: 'review-aspect-vintage',
    madeIn: 'review-aspect-made-in',
    serialNumber: 'review-aspect-serial-number',
    measurements: 'review-aspect-measurements',
};

function isFieldConfirmedOnItem(item, field) {
    const provenance = asObject(readProp(item, 'provenance')) || {};
    const aliases = FIELD_ALIAS_GROUPS[field] || [field];
    return aliases.some((key) => readNestedProp(provenance, key, 'sellerConfirmed') === true);
}

const CONDITION_CHIP_LABELS = {
    '1000': '1000 · New with tags',
    '1500': '1500 · New without tags',
    '3000': '3000 · Pre-owned',
    '4000': '4000 · Very Good',
    '5000': '5000 · Good',
    '6000': '6000 · Acceptable',
};

const NON_EDITABLE_ALERT_FIELDS = new Set(['demand', 'marketEvidence', 'title']);

function isNonApplicableFieldValue(val) {
    return /^n\/a\s*-\s*(bag|footwear)$/i.test(String(val || '').trim());
}

function formatSuggestedChipLabel(field, value) {
    const val = String(value || '').trim();
    if (!val) return '';
    if (field === 'cid' || field === 'condition') {
        return CONDITION_CHIP_LABELS[val] || val;
    }
    return val;
}

function buildUncertainAlert(field, rawEntry, item, photos) {
    const listing = asObject(readProp(item, 'listing')) || {};
    const obj = asObject(rawEntry) || {};
    const ref = buildPhotoRefFields(obj, photos);
    const currentValue = String(obj.value ?? listing[field] ?? '').trim();
    const rawSuggested = String(obj.suggestedValue || currentValue || '').trim();
    const rawAlt = String(obj.alternativeValue || '').trim();
    const suggestedValue = /^(not visible|unknown|n\/a|none)$/i.test(rawSuggested) ? '' : rawSuggested;
    const alternativeValue = /^(not visible|unknown|n\/a|none)$/i.test(rawAlt) ? '' : rawAlt;
    return {
        field,
        label: FIELD_DISPLAY_LABELS[field] || field,
        targetId: FIELD_REVIEW_TARGETS[field] || 'review-specifics',
        value: currentValue,
        suggestedValue,
        suggestedLabel: formatSuggestedChipLabel(field, suggestedValue),
        alternativeValue,
        alternativeLabel: formatSuggestedChipLabel(field, alternativeValue),
        reason: String(obj.reason || obj.evidence || 'Please confirm this value against the grouped photos.').trim(),
        confidence: String(obj.confidence || 'low').trim(),
        ...ref,
    };
}

export function getUncertainFieldAlerts(item) {
    if (!item || typeof item !== 'object') return [];
    const listing = asObject(readProp(item, 'listing')) || {};
    const provenance = asObject(readProp(item, 'provenance')) || {};
    const fieldEv = asObject(listing.fieldEvidence) || {};
    const photos = Array.isArray(item.photos) ? item.photos : [];
    const byField = new Map();
    const bagLike = ['169291', '169284'].includes(String(listing.cat || ''))
        || /bag|tote|cooler|backpack|purse|handbag/i.test(String(listing.type || ''))
        || isNonApplicableFieldValue(listing.st)
        || isNonApplicableFieldValue(listing.slv);

    const shouldSkipField = (field) => {
        if (!field || NON_EDITABLE_ALERT_FIELDS.has(field)) return true;
        if (!Object.prototype.hasOwnProperty.call(FIELD_REVIEW_TARGETS, field)) return true;
        if (isNonApplicableFieldValue(listing[field])) return true;
        if (bagLike && ['size', 'slv', 'nk', 'st'].includes(field)) return true;
        return false;
    };

    for (const rawEntry of Array.isArray(listing.uncertainFields) ? listing.uncertainFields : []) {
        const field = String(readProp(rawEntry, 'field') || '').trim();
        if (shouldSkipField(field) || isFieldConfirmedOnItem(item, field)) continue;
        byField.set(field, buildUncertainAlert(field, rawEntry, item, photos));
    }

    for (const sourceMap of [fieldEv, provenance]) {
        for (const [field, entry] of Object.entries(sourceMap)) {
            if (shouldSkipField(field) || !isFieldUncertain(entry) || isFieldConfirmedOnItem(item, field) || byField.has(field)) {
                continue;
            }
            byField.set(field, buildUncertainAlert(field, entry, item, photos));
        }
    }

    return Array.from(byField.values());
}

const CONDITION_DISPLAY = {
    '1000': 'New with tags',
    '1500': 'New without tags',
    '3000': 'Pre-owned',
    '4000': 'Pre-owned (Very Good)',
    '5000': 'Pre-owned (Good)',
    '6000': 'Pre-owned (Acceptable)',
};

function escHtml(value) {
    return String(value || '')
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;');
}

function isUsableDetailValue(val) {
    const text = String(val || '').trim();
    if (!text) return false;
    return !/^(not visible|unknown|n\/a|none|n\/a - bag|n\/a - footwear)$/i.test(text);
}

export function buildMobileDescription(source = {}, sellerLocation = 'Kettering, Ohio') {
    const title = String(source.title || 'Resale Item').trim();
    const cid = String(source.cid || '3000').trim();
    const condLabel = CONDITION_DISPLAY[cid] || 'Pre-owned';
    const issues = getVisibleConditionIssues({ listing: source, photos: source.photos || [] });
    const cnote = String(source.cnote || '').trim();

    let conditionHtml = '';
    if (issues.length > 0) {
        const issueRows = issues
            .slice(0, 6)
            .map((iss) => {
                const loc = iss.location ? ` (${escHtml(iss.location)})` : '';
                return `<li><strong>${escHtml(String(iss.severity || 'minor').toUpperCase())}${loc}:</strong> ${escHtml(iss.issue)}</li>`;
            })
            .join('');
        conditionHtml = `<p><strong>Condition (${escHtml(condLabel)}):</strong> Please review visible condition notes:</p><ul>${issueRows}</ul>`;
    } else if (cnote && !/^needs seller review/i.test(cnote)) {
        conditionHtml = `<p><strong>Condition (${escHtml(condLabel)}):</strong> ${escHtml(cnote)}</p>`;
    } else if (cid === '1000') {
        conditionHtml = '<p><strong>Condition (New with tags):</strong> Retail tag attached; no visible wear or flaws observed in photos.</p>';
    } else {
        conditionHtml = '<p><strong>Condition (Pre-owned):</strong> Clean overall with no major flaws noted in photos; please inspect all photos closely.</p>';
    }

    const rows = [
        ['Brand', source.brand],
        ['Model / Style', source.model],
        ['Department', source.dept],
        ['Type', source.type],
        ['Style', source.style],
        ['Size', source.size],
        ['Color', source.color],
        ['Material', source.mat],
        ['Pattern', source.pat],
        ['Sleeve Length', source.slv],
        ['Neckline', source.nk],
        ['Origin', source.madeIn],
        ['Tag / Style Code', source.serialNumber],
        ['Measurements', source.measurements],
    ].filter(([, value]) => isUsableDetailValue(value));

    const rowsHtml = rows.length
        ? `<ul>${rows.map(([label, value]) => `<li><strong>${escHtml(label)}:</strong> ${escHtml(value)}</li>`).join('')}</ul>`
        : '';
    return `<p><strong>${escHtml(title)}</strong></p>${conditionHtml}${rowsHtml}<p>Ships from ${escHtml(sellerLocation || 'Kettering, Ohio')}. 30-day returns accepted.</p>`;
}

export function formatProvenanceEvidenceSummary(provenance, fields = ['brand', 'model', 'size', 'color', 'type', 'mat', 'madeIn']) {
    const prov = asObject(provenance);
    if (!prov) return '';
    return fields
        .filter((field) => prov[field] !== undefined && prov[field] !== null)
        .map((field) => {
            const label = FIELD_DISPLAY_LABELS[field] || field;
            const info = formatProvenanceClassification(prov[field]);
            return `${label}: ${info.label}`;
        })
        .join(' · ');
}

export function formatCompactPriceEvidence(evidence) {
    const ev = asObject(evidence) || {};
    if (ev.soldCount > 0) {
        return `${ev.soldCount} sold comps · $${ev.soldLow.toFixed(2)}–$${ev.soldHigh.toFixed(2)}`;
    }
    if (ev.activeCount > 0) {
        return `${ev.activeCount} active comps · $${ev.activeLow.toFixed(2)}–$${ev.activeHigh.toFixed(2)}`;
    }
    if (ev.aiEstimatedPrice) {
        return `Photo estimate: $${ev.aiEstimatedPrice.toFixed(2)} · No live eBay comps`;
    }
    return 'No price tag or live eBay comps — enter your price';
}

const REQUIRED_BLOCKING_FIELDS = new Set(['title', 'price', 'cat', 'size']);
const BAG_REVIEW_CATS = new Set(['169291', '169284']);

function isBagListingForReview(listing) {
    if (BAG_REVIEW_CATS.has(String(listing.cat || ''))) return true;
    if (/bag|tote|cooler|backpack|purse|handbag/i.test(String(listing.type || ''))) return true;
    return isNonApplicableFieldValue(listing.size);
}

function makeBlockingFix(field, label, reason, targetId, jumpLabel, suggestedValue = '', suggestedLabel = '') {
    return {
        status: 'fix',
        kind: field === 'price' ? 'price' : 'required',
        field,
        label,
        photoLabel: '',
        reason,
        targetId,
        jumpLabel,
        suggestedValue,
        suggestedLabel,
        alternativeValue: '',
        alternativeLabel: '',
        canKeepBlank: false,
    };
}

function buildMissingPriceAction(listing, evidence) {
    if (toPositiveNumber(listing.price) !== null) return null;
    const est = toPositiveNumber(readProp(evidence, 'aiEstimatedPrice'));
    if (est !== null) {
        const estStr = est.toFixed(2);
        return makeBlockingFix(
            'price',
            'Listing price',
            `Photo estimate is $${estStr} without live eBay comps — confirm or type your price.`,
            'review-price',
            'Enter Price',
            estStr,
            `$${estStr}`,
        );
    }
    return makeBlockingFix(
        'price',
        'Listing price',
        'No retail price tag or live eBay comps — enter a fixed price above.',
        'review-price',
        'Enter Price',
    );
}

function buildMissingTextAction(value, field, label, reason, targetId, jumpLabel) {
    if (String(value || '').trim()) return null;
    return makeBlockingFix(field, label, reason, targetId, jumpLabel);
}

function buildMissingSizeAction(listing) {
    if (isBagListingForReview(listing)) return null;
    return buildMissingTextAction(
        listing.size,
        'size',
        'Label size',
        'Confirm or enter the garment or shoe size.',
        'review-aspect-size',
        'Enter Size',
    );
}

function collectMissingBlockingActions(listing, evidence) {
    return [
        buildMissingTextAction(listing.title, 'title', 'Listing title', 'Add a factual title before approving.', 'review-title', 'Edit Title'),
        buildMissingTextAction(listing.cat, 'cat', 'eBay category', 'Select a matching eBay leaf category.', 'review-category', 'Choose Category'),
        buildMissingSizeAction(listing),
        buildMissingPriceAction(listing, evidence),
    ].filter(Boolean);
}

function buildAlertOpeningAction(first, remainingFixes) {
    const sug = first.suggestedValue || '';
    const alt = first.alternativeValue || '';
    return {
        status: 'fix',
        kind: 'uncertain',
        field: first.field,
        label: first.label,
        photoLabel: first.photoLabel || '',
        reason: first.reason,
        targetId: first.targetId,
        jumpLabel: `Edit ${first.label}`,
        suggestedValue: sug,
        suggestedLabel: first.suggestedLabel || sug,
        alternativeValue: alt,
        alternativeLabel: first.alternativeLabel || alt,
        canKeepBlank: !REQUIRED_BLOCKING_FIELDS.has(first.field),
        remainingFixes,
    };
}

const READY_OPENING_ACTION = {
    status: 'ready',
    kind: 'ready',
    field: '',
    label: 'Ready to approve',
    photoLabel: '',
    reason: 'All required details are confirmed — tap Approve & Next to continue.',
    targetId: '',
    jumpLabel: '',
    suggestedValue: '',
    suggestedLabel: '',
    alternativeValue: '',
    alternativeLabel: '',
    canKeepBlank: false,
    remainingFixes: 0,
};

function resolveOpeningInputs(item, providedEvidence, providedAlerts) {
    return {
        listing: asObject(readProp(item, 'listing')) || {},
        evidence: asObject(providedEvidence) || getMarketPricingEvidence(item),
        alerts: Array.isArray(providedAlerts) ? providedAlerts : getUncertainFieldAlerts(item),
    };
}

const JUDGMENT_ALERT_FIELDS = new Set(['brand', 'size', 'cat', 'cid', 'color', 'type', 'madeIn', 'mat', 'dept']);

function isJudgmentAlert(alert) {
    return JUDGMENT_ALERT_FIELDS.has(alert.field);
}

function buildReadyAction(optionalCount) {
    const note = optionalCount > 0
        ? ` ${optionalCount} optional detail${optionalCount === 1 ? '' : 's'} can stay blank (listed below).`
        : '';
    return {
        ...READY_OPENING_ACTION,
        reason: `${READY_OPENING_ACTION.reason}${note}`,
        remainingFixes: 0,
        optionalCount,
    };
}

export function getOpeningReviewAction(item, providedEvidence = null, providedAlerts = null) {
    const { listing, evidence, alerts } = resolveOpeningInputs(item, providedEvidence, providedAlerts);
    const missing = collectMissingBlockingActions(listing, evidence);
    const blocking = alerts.filter(isJudgmentAlert);
    const optionalCount = alerts.length - blocking.length;
    if (blocking.length > 0) {
        const alertFields = new Set(blocking.map((a) => a.field));
        const extraMissing = missing.filter((m) => !alertFields.has(m.field)).length;
        return buildAlertOpeningAction(blocking[0], blocking.length - 1 + extraMissing);
    }
    if (missing.length > 0) {
        return { ...missing[0], remainingFixes: missing.length - 1 };
    }
    return buildReadyAction(optionalCount);
}
