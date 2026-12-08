import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';

import {
    buildMobileDescription,
    combinePatchMaps,
    findFirstMissingFieldTarget,
    formatCompactPriceEvidence,
    formatPhotoSourceLabel,
    formatProvenanceClassification,
    getMarketPricingEvidence,
    getOpeningReviewAction,
    getPriceTiers,
    getTitleCandidateEntries,
    getUncertainFieldAlerts,
    INSUFFICIENT_MARKET_MESSAGE,
    mergePolledItemsWithPending,
} from './workspace-helpers.js';

const root = path.resolve(process.cwd(), 'src');
const component = fs.readFileSync(path.join(root, 'lib/components/InventoryWorkspace.svelte'), 'utf8');
const previewComponent = fs.readFileSync(path.join(root, 'lib/components/ListingDraftPreview.svelte'), 'utf8');
const appComponent = fs.readFileSync(path.join(root, 'App.svelte'), 'utf8');
const api = fs.readFileSync(path.join(root, 'lib/api.js'), 'utf8');

test('persisted inventory workspace exposes the required durable workflow controls and mobile responsive layout', () => {
    for (const marker of [
        'New inventory',
        'Upload photos',
        'Analyze &amp; create item from',
        'updateInventoryItem',
        'Approve',
        'Search',
        'Status',
        'Photo grouping saved.',
        'Suggest groups',
        'duplicate pair',
        'Re-analyze stored photos',
        'Photo Gallery & Groups',
        'Loose / Unassigned Photos',
        'Item Groups',
        'Observed Physical Facts',
        'AI Inferences (Advisory)',
        'Marketplace Pricing Evidence',
        'setItemCoverPhoto',
        'reorderItemPhoto',
        'removePhotoFromItem',
        'createItemFromSelectedPhotos',
        'moveSelectedPhotosToItem',
        'splitItemPhotos',
        'mergeItems',
        'pollBatchAnalysisResults',
        '@media (max-width: 768px)',
        'mobile-sticky-footer',
        'Review item',
        'inspector-title-input',
        'inspector-price-input',
        'inspector-category-input',
    ]) {
        assert.ok(component.includes(marker), `missing workspace marker: ${marker}`);
    }
});

test('workspace helpers extract Quick/Balanced/Premium tiers and object titleCandidates correctly', () => {
    const item = {
        pricingOptions: {
            quick_sale: { price: 16.0, label: 'Fast sale' },
            balanced: { price: 20.0, label: 'Balanced' },
            premium: { price: 29.99, label: 'Premium' },
        },
        titleCandidates: {
            search_first: { title: 'Chaps Ralph Lauren Color Block Polo Shirt M Cotton', length: 49, score: 95 },
            balanced: { title: 'Chaps Green Cotton Polo Shirt Medium', length: 36, score: 90 },
        },
    };
    const tiers = getPriceTiers(item);
    assert.equal(tiers.quickSale, 16.0);
    assert.equal(tiers.balanced, 20.0);
    assert.equal(tiers.premium, 29.99);

    const cands = getTitleCandidateEntries(item);
    assert.equal(cands.length, 2);
    assert.equal(cands[0].key, 'search_first');
    assert.equal(cands[0].length, 49);
});

test('market evidence separates AI estimate from comps and surfaces explicit insufficient-evidence state', () => {
    const fallbackItem = {
        listing: {
            price: '20.00',
            aiEstimatedPrice: 20.0,
            soldPricing: { status: 'not_configured', sampleSize: 0 },
            activeListingEstimate: { status: 'no_matches', sampleSize: 0 },
        },
    };
    const evFallback = getMarketPricingEvidence(fallbackItem);
    assert.equal(evFallback.insufficient, true);
    assert.equal(evFallback.marketMessage, INSUFFICIENT_MARKET_MESSAGE);
    assert.equal(evFallback.soldPrice, null);
    assert.equal(evFallback.activePrice, null);
    assert.equal(evFallback.aiEstimatedPrice, 20.0);

    const activeItem = {
        listing: {
            price: '20.00',
            aiEstimatedPrice: 24.0,
            soldPricing: { status: 'not_configured', sampleSize: 0 },
            activeListingEstimate: {
                status: 'ok',
                sampleSize: 25,
                lowActivePrice: 12.0,
                medianActivePrice: 20.0,
                highActivePrice: 77.88,
            },
        },
    };
    const evActive = getMarketPricingEvidence(activeItem);
    assert.equal(evActive.insufficient, false);
    assert.equal(evActive.activeCount, 25);
    assert.equal(evActive.activePrice, 20.0);
    assert.equal(evActive.activeLow, 12.0);
    assert.equal(evActive.activeHigh, 77.88);
    assert.equal(evActive.aiEstimatedPrice, 24.0);
    assert.equal(evActive.soldPrice, null);
});

test('provenance classification distinguishes observed, seller, AI inference, market evidence, and fallback', () => {
    assert.equal(formatProvenanceClassification({ source: 'observed_photo_fact' }).category, 'observed_photo_fact');
    assert.equal(formatProvenanceClassification({ source: 'seller_input', sellerConfirmed: true }).category, 'seller_input');
    assert.equal(formatProvenanceClassification({ source: 'ai_inference' }).category, 'ai_inference');
    assert.equal(formatProvenanceClassification({ source: 'market_active_comp' }).category, 'market_evidence');
    assert.equal(formatProvenanceClassification({ source: 'market_sold_comp' }).category, 'market_evidence');
    assert.equal(formatProvenanceClassification({ source: 'demand_signal' }).category, 'market_evidence');
    assert.equal(formatProvenanceClassification({ source: 'fallback_estimate' }).category, 'fallback_estimate');
});

test('mergePolledItemsWithPending preserves unsaved edits and findFirstMissingFieldTarget locates missing inputs', () => {
    const serverItems = [
        {
            id: 'item-1',
            workflowStatus: 'needs_review',
            listing: { title: 'AI Generated Title', price: '22.00', cat: '' },
            provenance: { title: { source: 'demand_signal', sellerConfirmed: false } },
        },
    ];
    const currentItems = [
        {
            id: 'item-1',
            listing: { title: 'My Unsaved Seller Title', price: '22.00', cat: '' },
        },
    ];
    const pending = new Map([['item-1', { title: 'My Unsaved Seller Title', confirmField: 'title' }]]);
    const merged = mergePolledItemsWithPending(serverItems, currentItems, pending);
    assert.equal(merged[0].listing.title, 'My Unsaved Seller Title');
    assert.equal(merged[0].provenance.title.sellerConfirmed, true);

    const target = findFirstMissingFieldTarget(merged);
    assert.equal(target.item.id, 'item-1');
    assert.equal(target.fieldId, 'inspector-category-input');

    const evtTarget = findFirstMissingFieldTarget(merged, { type: 'click', target: {} });
    assert.equal(evtTarget.item.id, 'item-1');
    assert.equal(evtTarget.fieldId, 'inspector-category-input');

    const inflight = new Map([['item-1', { price: '28.50', confirmField: 'price' }]]);
    const queued = new Map([['item-1', { title: 'Newer Unsaved Title' }]]);
    const protectedPatches = combinePatchMaps(inflight, queued);
    const currentForInflight = [
        {
            id: 'item-1',
            listing: { title: 'Newer Unsaved Title', price: '28.50', cat: '' },
        },
    ];
    const afterStalePoll = mergePolledItemsWithPending(serverItems, currentForInflight, protectedPatches);
    assert.equal(afterStalePoll[0].listing.price, '28.50');
    assert.equal(afterStalePoll[0].listing.title, 'Newer Unsaved Title');
    assert.equal(afterStalePoll[0].provenance.price.sellerConfirmed, true);
});

test('inventory API contract includes seller-scoped persistence operations', () => {
    for (const marker of [
        '/api/inventory/batches',
        'registerInventoryPhotos',
        'createInventoryItem',
        'updateInventoryItemPhotos',
        'deleteInventoryItem',
        'inventoryMergeItems',
        'inventoryListBatchPhotos',
        'approveInventoryItem',
        'revokeInventoryItemApproval',
        'proposeInventoryGroups',
        'startInventoryReanalysis',
    ]) {
        assert.ok(api.includes(marker), `missing API marker: ${marker}`);
    }
});

test('mobile review helpers format photo labels, 1-tap uncertain suggestions, and structured condition HTML', () => {
    const label = formatPhotoSourceLabel(
        { sourcePhotoIndex: 1, sourceType: 'tag_text', sourcePhotoFilename: 'IMG_4001.jpg' },
        [{ id: 'p1', originalFilename: 'IMG_4001.jpg' }],
    );
    assert.equal(label, 'Tag · Photo #1 (IMG_4001.jpg)');

    const alerts = getUncertainFieldAlerts({
        id: 'item-1',
        photos: [{ id: 'p1', originalFilename: 'IMG_4001.jpg' }],
        listing: {
            mat: '',
            uncertainFields: [
                {
                    field: 'mat',
                    value: '',
                    suggestedValue: 'Synthetic Mesh',
                    sourcePhotoIndex: 1,
                    reason: 'Confirm upper material.',
                },
            ],
        },
        provenance: {},
    });
    assert.equal(alerts.length, 1);
    assert.equal(alerts[0].suggestedValue, 'Synthetic Mesh');
    assert.equal(alerts[0].targetId, 'review-aspect-material');

    const desc = buildMobileDescription({
        title: 'Adidas Terrex Trail Running Shoes US 14',
        cid: '3000',
        brand: 'Adidas',
        size: 'US 14',
        conditionIssues: [
            { severity: 'minor', location: 'Toe cap', issue: 'Light dirt scuffs on outsole.' },
        ],
    });
    assert.ok(desc.includes('Pre-owned'));
    assert.ok(desc.includes('Light dirt scuffs on outsole.'));
    assert.ok(desc.includes('US 14'));
    const filteredAlerts = getUncertainFieldAlerts({
        id: 'item-bag',
        listing: {
            cat: '169291',
            type: 'Tote Bag',
            size: 'N/A - bag',
            cid: '',
            uncertainFields: [
                { field: 'size', reason: 'No size shown' },
                { field: 'demand', reason: 'Insufficient market evidence' },
                { field: 'marketEvidence', reason: 'No market comps' },
                { field: 'cid', suggestedValue: '1000', reason: 'Confirm condition' },
            ],
        },
        provenance: {
            demand: { source: 'fallback_estimate', confidence: 'low' },
            marketEvidence: { source: 'fallback_estimate', confidence: 'low' },
        },
    });
    assert.equal(filteredAlerts.length, 1);
    assert.equal(filteredAlerts[0].field, 'cid');
    assert.equal(filteredAlerts[0].suggestedValue, '1000');
    assert.equal(filteredAlerts[0].suggestedLabel, '1000 · New with tags');
});

test('mobile review and draft preview components expose cover selection, 1-tap callouts, eBay gaps, and Approve & Next', () => {
    for (const marker of [
        'Opening review summary',
        'First thing to fix',
        'Price and supporting evidence',
        'Make cover',
        'Listing at a glance',
        'Needs your call',
        'Needs real eBay data',
        'Seller Hub draft preview',
    ]) {
        assert.ok(previewComponent.includes(marker), `missing preview marker: ${marker}`);
    }
    assert.ok(appComponent.includes('Approve &amp; Next'));
    assert.ok(appComponent.includes('bind:item'));
    assert.ok(appComponent.includes('chooseCover'));
    assert.ok(appComponent.includes('applySuggestion'));
    assert.ok(!appComponent.includes('`${field}: ${source}`'), 'legacy [object Object] provenance interpolation must be removed');
});

test('getOpeningReviewAction prioritizes uncertain judgment calls, then missing price/required fields, then Ready to approve', () => {
    const toteWithUncertainBrand = {
        listing: {
            title: 'Tote Bag Light Blue and Dark Green',
            cat: '169291',
            type: 'Tote Bag',
            price: '',
            brand: '',
            uncertainFields: [{ field: 'brand', suggestedValue: 'Business & Pleasure', reason: 'Confirm stylized patch logo.' }],
        },
        provenance: {},
        photos: [],
    };
    const step1 = getOpeningReviewAction(toteWithUncertainBrand);
    assert.equal(step1.status, 'fix');
    assert.equal(step1.field, 'brand');
    assert.equal(step1.suggestedValue, 'Business & Pleasure');
    assert.equal(step1.canKeepBlank, true);
    assert.equal(step1.remainingFixes, 1);

    const shirtWithPhotoEstimate = {
        listing: {
            title: 'Baby Phat Toddler T-Shirt Size 2T Beige',
            cat: '175525',
            type: 'T-Shirt',
            size: '2T',
            brand: 'Baby Phat',
            price: '',
            aiEstimatedPrice: 12.0,
        },
        provenance: {},
        photos: [],
    };
    const ev = getMarketPricingEvidence(shirtWithPhotoEstimate);
    assert.equal(formatCompactPriceEvidence(ev), 'Photo estimate: $12.00 · No live eBay comps');
    const step2 = getOpeningReviewAction(shirtWithPhotoEstimate, ev);
    assert.equal(step2.status, 'fix');
    assert.equal(step2.field, 'price');
    assert.equal(step2.suggestedValue, '12.00');
    assert.equal(step2.suggestedLabel, '$12.00');

    const readyItem = {
        listing: {
            ...shirtWithPhotoEstimate.listing,
            price: '18.00',
        },
        provenance: {},
        photos: [],
    };
    const step3 = getOpeningReviewAction(readyItem);
    assert.equal(step3.status, 'ready');
    assert.equal(step3.label, 'Ready to approve');
});


