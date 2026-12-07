export const EMPTY_ITEM = {
    sku: '', quantity: '1', upc: '', title: '', price: '', cid: '3000', cnote: '', cat: '', categoryName: '', brand: '',
    size: '', color: '', dept: '', type: '', style: '', mat: '', pat: '',
    model: '', theme: '', slv: '', nk: '', sea: 'All Seasons', occ: 'Casual', st: 'Regular',
    vin: 'No', desc: '', notes: '', madeIn: '', serialNumber: '',
    measurements: '', pic: '', itemSpecifics: {}
};

export const CATEGORY_OPTIONS = [
    { value: '', label: 'Search live eBay categories (hats, kids, accessories, etc.)' },
    { value: '15724', label: "Women's Tops / Blouses / Sports Bras / Crop Tops" },
    { value: '63861', label: "Women's Dresses" },
    { value: '63867', label: "Women's Jeans / Pants" },
    { value: '11484', label: "Women's Sweaters / Cardigans / Men's Sweaters / Hoodies" },
    { value: '57988', label: "Women's / Men's Jackets / Coats" },
    { value: '63866', label: "Women's Skirts" },
    { value: '185100', label: "Women's Activewear Pants / Leggings" },
    { value: '15687', label: "Men's T-Shirts" },
    { value: '11483', label: "Men's Jeans" },
    { value: '57990', label: "Men's Casual Shirts / Polos" },
    { value: '155183', label: "Men's Sweatshirts / Hoodies" },
    { value: '93427', label: "Men's Casual Shoes / Boat Shoes" },
    { value: '15709', label: "Men's Athletic Shoes / Sneakers" },
    { value: '95672', label: "Women's Athletic Shoes / Sneakers" },
    { value: '51581', label: "Girls' Tops & T-Shirts" },
    { value: '175525', label: "Baby & Toddler Tops & T-Shirts" },
    { value: '169291', label: 'Handbags / Clutches / Crossbodies / Cooler Totes' },
    { value: '169284', label: 'Backpacks' }
];

const BAG_CATEGORY_SET = new Set(['169291', '169284']);
const SHOE_CATEGORY_SET = new Set(['93427', '15709', '95672']);
const CONDITION_NOTE_REQUIRED_SET = new Set(['3000', '5000', '6000']);
const PLACEHOLDER_VALUE_SET = new Set(['not visible', 'unknown', 'n/a']);
const BAG_TYPE_PATTERN = /handbag|crossbody|clutch|backpack|tote|purse|cooler/i;
const SHOE_TYPE_PATTERN = /shoe|sneaker|trainer|trail|hiking|boot|loafer|sandal/i;
const APPAREL_TYPE_PATTERN = /shirt|top|dress|jean|pant|skirt|sweater|jacket|coat|shoe|sneaker|boot|sandal/i;

function textOf(value) {
    if (value === undefined || value === null) return '';
    return String(value);
}

function isBag(item) {
    if (BAG_CATEGORY_SET.has(textOf(item.cat))) return true;
    return BAG_TYPE_PATTERN.test(textOf(item.type));
}

function isShoe(item) {
    if (SHOE_CATEGORY_SET.has(textOf(item.cat))) return true;
    return SHOE_TYPE_PATTERN.test(textOf(item.type));
}

function applyCategorySpecificDefaults(next) {
    if (isBag(next)) {
        next.slv = 'N/A - bag';
        next.nk = 'N/A - bag';
        next.size = 'N/A - bag';
        next.st = 'N/A - bag';
        return;
    }
    if (isShoe(next)) {
        next.slv = 'N/A - footwear';
        next.nk = 'N/A - footwear';
    }
}

function normalizeVintageValue(vin) {
    return vin === 'Yes (pre-1999)' ? 'Yes (pre-1999)' : 'No';
}

function formatBoundedTitle(rawTitle, vintage) {
    const base = textOf(rawTitle);
    if (vintage === 'Yes (pre-1999)' && !/vintage/i.test(base)) {
        return `Vintage ${base}`.trim().slice(0, 80);
    }
    return base.slice(0, 80);
}

export function applyClientItemRules(item) {
    const next = { ...EMPTY_ITEM, ...(item || {}) };
    applyCategorySpecificDefaults(next);
    next.vin = normalizeVintageValue(next.vin);
    next.title = formatBoundedTitle(next.title, next.vin);
    return next;
}

function parsePositivePrice(rawPrice) {
    const parsed = Number.parseFloat(rawPrice);
    if (Number.isFinite(parsed) && parsed > 0) return parsed;
    return null;
}

export function normalizeClientItem(item) {
    const out = applyClientItemRules(item);
    const positive = parsePositivePrice(out.price);
    out.price = positive !== null ? positive : textOf(out.price).trim();
    return out;
}

export function normalizeClientPayloadItem(item) {
    const out = applyClientItemRules(item);
    const positive = parsePositivePrice(out.price);
    if (positive === null) {
        throw new Error('Enter a positive fixed price.');
    }
    out.price = positive;
    return out;
}

function buildTitleReadinessCheck(title) {
    const titleLength = textOf(title).trim().length;
    const hint = titleLength < 45
        ? 'Add confirmed brand, item type, size, color, and key material or style.'
        : 'Keep titles factual and within eBay’s 80-character limit.';
    return {
        label: 'Search-ready title',
        complete: titleLength >= 45 && titleLength <= 80,
        hint,
    };
}

function isConditionDetailComplete(listing) {
    if (listing.cnote) return true;
    return !CONDITION_NOTE_REQUIRED_SET.has(textOf(listing.cid));
}

function hasCoreSpecifics(listing) {
    if (!listing.type) return false;
    return Boolean(listing.color);
}

function hasSizeOrMeasurements(listing) {
    if (listing.size) return true;
    return Boolean(listing.measurements);
}

function sizeHintForType(type) {
    if (APPAREL_TYPE_PATTERN.test(textOf(type))) {
        return 'Add label size and measurements buyers can compare.';
    }
    return 'Add confirmed dimensions when they affect fit or compatibility.';
}

function isCompletedCheck(check) {
    return check.complete;
}

export function listingReadiness(item) {
    const listing = applyClientItemRules(item);
    const checks = [
        buildTitleReadinessCheck(listing.title),
        { label: 'Verified eBay category', complete: Boolean(listing.cat), hint: 'Choose a matching eBay leaf category.' },
        { label: 'Brand', complete: Boolean(listing.brand), hint: 'Use No Brand or Not visible only when accurate.' },
        { label: 'Price', complete: parsePositivePrice(listing.price) !== null, hint: 'Set a positive fixed price after reviewing the market evidence.' },
        { label: 'Condition detail', complete: isConditionDetailComplete(listing), hint: 'Describe visible wear, flaws, or why the item is new.' },
        { label: 'Core item specifics', complete: hasCoreSpecifics(listing), hint: 'Confirm the item type and color buyers will filter for.' },
        { label: 'Size or dimensions', complete: hasSizeOrMeasurements(listing), hint: sizeHintForType(listing.type) },
        { label: 'Description', complete: Boolean(textOf(listing.desc).trim()), hint: 'Generate, then verify, a factual description.' },
    ];
    const completeCount = checks.filter(isCompletedCheck).length;
    return {
        score: Math.round((completeCount / checks.length) * 100),
        completeCount,
        totalCount: checks.length,
        checks,
    };
}

export function cleanPlaceholderValue(value) {
    const text = textOf(value).trim();
    if (PLACEHOLDER_VALUE_SET.has(text.toLowerCase())) return '';
    return text;
}

export function reviewAspectId(name) {
    return 'review-aspect-' + textOf(name).trim().toLowerCase().replace(/[^a-z0-9]+/g, '-');
}
