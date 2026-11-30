import { normalizeClientItem, normalizeClientPayloadItem } from './ebay.js';
import { retryWithBackoff, getCachedCategorySearch, setCategorySearchCache } from './utils.js';
import { getAccessToken } from './neon-auth.js';

const PUBLIC_API_URL = import.meta.env.DEV
    ? import.meta.env.VITE_PUBLIC_API_URL || import.meta.env.VITE_API_BASE_URL || ''
    : '';

function baseUrl() {
    return (PUBLIC_API_URL || '').replace(/\/+$/, '');
}

async function authenticatedFetch(url, options = {}) {
    const token = await getAccessToken();
    if (!token) {
        const error = new Error('Your session has expired. Please sign in again.');
        error.status = 401;
        throw error;
    }

    const headers = new Headers(options.headers || {});
    headers.set('Authorization', `Bearer ${token}`);
    return fetch(url, { ...options, headers });
}

async function parseResponse(res) {
    const contentType = (res.headers?.get('content-type') || '').toLowerCase();
    const body = contentType.includes('application/json') ? await res.json() : await res.text();
    if (!res.ok) {
        const htmlError = typeof body === 'string' && /<!doctype html|<html[\s>]/i.test(body);
        const message = htmlError
            ? `The server returned a temporary application error (${res.status}). Please retry in a moment.`
            : typeof body === 'object' ? body.error : body;
        const error = new Error(message || `Request failed: ${res.status}`);
        error.status = res.status;
        if (body && typeof body === 'object') {
            error.providerFailures = body.provider_errors || body.providerFailures || [];
            error.retryAfterSeconds = body.retry_after_seconds || body.retryAfterSeconds || null;
            error.canTryAlternate = Boolean(body.can_try_alternate || body.canTryAlternate);
            error.alternateProvider = body.alternate_provider || body.alternateProvider || '';
            error.allProvidersUnavailable = Boolean(body.all_providers_unavailable || body.allProvidersUnavailable);
        }
        throw error;
    }
    return body;
}

export async function analyzeImages(files, sellerDefaults = {}, options = {}) {
    const form = new FormData();
    for (const file of files.slice(0, 5)) form.append('file', file);
    form.append('sellerDefaults', JSON.stringify({ ...sellerDefaults, analysisHints: options.analysisHints || {} }));
    const res = await authenticatedFetch(`${baseUrl()}/api/analysis/start`, { method: 'POST', body: form });
    const body = await parseResponse(res);
    return body.result || body;
}

export async function listingAnalysisJob(jobId) {
    const res = await authenticatedFetch(`${baseUrl()}/api/analysis/jobs/${encodeURIComponent(jobId)}`);
    const body = await parseResponse(res);
    return body.result || body;
}

export async function startNvidiaAnalysis(files, sellerDefaults = {}, analysisHints = {}) {
    const form = new FormData();
    for (const file of files.slice(0, 3)) form.append('file', file);
    form.append('sellerDefaults', JSON.stringify({ ...sellerDefaults, analysisHints }));
    const res = await authenticatedFetch(`${baseUrl()}/api/nvidia/analyze/start`, { method: 'POST', body: form });
    const body = await parseResponse(res);
    return body.result || body;
}

export async function photoStorageStatus() {
    try {
        const res = await authenticatedFetch(`${baseUrl()}/api/photos/storage`);
        const body = await parseResponse(res);
        return body.result || body;
    } catch (error) {
        // /health exposes only non-secret capability flags. Use it to avoid a
        // false "not configured" banner during auth/session initialization;
        // photo uploads remain protected by authenticatedFetch.
        const health = await fetch(`${baseUrl()}/health`);
        const body = await parseResponse(health);
        if (body?.photo_storage) return body.photo_storage;
        throw error;
    }
}

export async function uploadListingPhotos(files, listingKey = 'unassigned') {
    const form = new FormData();
    for (const file of files.slice(0, 12)) form.append('file', file);
    form.append('listingKey', listingKey);
    const res = await authenticatedFetch(`${baseUrl()}/api/photos`, { method: 'POST', body: form });
    const body = await parseResponse(res);
    return body.result || body;
}

export async function health() {
    const res = await authenticatedFetch(`${baseUrl()}/health`);
    return parseResponse(res);
}

export async function downloadCSV(items, defaults = {}) {
    const res = await authenticatedFetch(`${baseUrl()}/export/csv`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ items: items.map((item) => normalizeClientItem(item)), sellerDefaults: defaults })
    });
    if (!res.ok) {
        const body = await res.json().catch(() => ({}));
        throw new Error(body.error || `CSV export failed: ${res.status}`);
    }
    const blob = await res.blob();
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = `hht_ebay_listings_${new Date().toISOString().slice(0, 10)}.csv`;
    document.body.appendChild(a);
    a.click();
    document.body.removeChild(a);
    URL.revokeObjectURL(url);
}

export async function downloadDraftCSV(items) {
    const res = await authenticatedFetch(`${baseUrl()}/export/draft-csv`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ items: items.map((item) => normalizeClientItem(item)) })
    });
    if (!res.ok) {
        const body = await res.json().catch(() => ({}));
        throw new Error(body.error || `Draft CSV export failed: ${res.status}`);
    }
    const blob = await res.blob();
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = `hht_ebay_drafts_${new Date().toISOString().slice(0, 10)}.csv`;
    document.body.appendChild(a);
    a.click();
    document.body.removeChild(a);
    URL.revokeObjectURL(url);
}

// Retry-enabled eBay mutations
export async function createEbayDraft(item) {
    return retryWithBackoff(async () => {
        const res = await authenticatedFetch(`${baseUrl()}/api/ebay/drafts`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ item: normalizeClientPayloadItem(item) })
        });
        const body = await parseResponse(res);
        return body.result || body;
    }, 3);
}

export async function updateEbayOffer(offerId, item) {
    return retryWithBackoff(async () => {
        const res = await authenticatedFetch(`${baseUrl()}/api/ebay/offers/${encodeURIComponent(offerId)}`, {
            method: 'PUT',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ item: normalizeClientPayloadItem(item) })
        });
        const body = await parseResponse(res);
        return body.result || body;
    }, 3);
}

export async function sendDraftFeed(items) {
    const itemIds = items.map((item) => item.inventoryItemId).filter(Boolean);
    if (itemIds.length !== items.length) {
        throw new Error('Only persisted, seller-approved inventory items can be submitted to Seller Hub drafts.');
    }
    return retryWithBackoff(async () => {
        const res = await authenticatedFetch(`${baseUrl()}/api/ebay/draft-feed`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ itemIds })
        });
        const body = await parseResponse(res);
        return body.result || body;
    }, 3);
}

export function ebayFeedTask(taskId) {
    return commerceRequest(`/api/ebay/feed/tasks/${encodeURIComponent(taskId)}`);
}

export function ebayOAuthStatus() {
    return commerceRequest('/api/ebay/oauth/status');
}

export function ebayOAuthProbeScopes() {
    return commerceRequest('/api/ebay/oauth/probe-scopes', { method: 'POST', body: '{}' });
}

export async function ebayOAuthStart() {
    const res = await authenticatedFetch(`${baseUrl()}/api/ebay/oauth/start`);
    return parseResponse(res);
}

// Category search with caching
export async function ebayCategorySuggestions(query) {
    const cached = getCachedCategorySearch(query);
    if (cached) return cached;

    const result = await commerceRequest(`/api/ebay/categories?q=${encodeURIComponent(query)}`);
    setCategorySearchCache(query, result);
    return result;
}

export function ebayCategoryAspects(categoryId) {
    return commerceRequest(`/api/ebay/categories/${encodeURIComponent(categoryId)}/aspects`);
}

async function commerceRequest(path, options = {}) {
    const res = await authenticatedFetch(`${baseUrl()}${path}`, options);
    const body = await parseResponse(res);
    return body.result || body;
}

export function commerceDashboard() {
    return commerceRequest('/api/commerce/dashboard');
}

export function commerceListings() {
    return commerceRequest('/api/commerce/listings');
}

export function commerceImport() {
    return commerceRequest('/api/commerce/import', { method: 'POST' });
}

export function commerceImportActive() {
    return commerceRequest('/api/commerce/import-active', { method: 'POST' });
}

export function commerceStartActiveImport() {
    return commerceRequest('/api/commerce/import-active/start', { method: 'POST' });
}

export function commerceStartPerformanceSync(days = 30, listingIds = []) {
    return commerceRequest('/api/commerce/performance/sync/start', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ days, listingIds }),
    });
}

export function commercePerformance() {
    return commerceRequest('/api/commerce/performance');
}

export function commerceStartFulfillmentSync(days = 90) {
    return commerceRequest('/api/commerce/performance/orders/sync/start', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ days }),
    });
}

export function commerceApproveRotation(actionIds) {
    return commerceRequest('/api/commerce/rotation/approve', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ actionIds }),
    });
}

export function commerceJob(jobId) {
    return commerceRequest(`/api/commerce/jobs/${encodeURIComponent(jobId)}`);
}

export function commerceStartEnrichment(listingIds) {
    return commerceRequest('/api/commerce/enrich/start', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ listingIds }),
    });
}

export function commerceStartFullEnrichment(resumeFailed = false) {
    return commerceRequest('/api/commerce/enrich/full/start', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ resumeFailed }),
    });
}

export function enrichedCatalogPage(page = 1, pageSize = 25) {
    const safePage = Math.max(1, Number(page) || 1);
    const safePageSize = Math.min(25, Math.max(1, Number(pageSize) || 25));
    return commerceRequest(`/api/catalog/enriched?page=${safePage}&pageSize=${safePageSize}`);
}

export function commerceAudit() {
    return commerceRequest('/api/commerce/audit', { method: 'POST' });
}

export function commerceStartAudit() {
    return commerceRequest('/api/commerce/audit/start', { method: 'POST' });
}

export function commerceRecommendations(status = '') {
    const query = status ? `?status=${encodeURIComponent(status)}` : '';
    return commerceRequest(`/api/commerce/recommendations${query}`);
}

export function commerceRecommendationsPage(status = '', page = 1, pageSize = 25) {
    const query = new URLSearchParams({
        page: String(Math.max(1, Number(page) || 1)),
        pageSize: String(Math.min(25, Math.max(1, Number(pageSize) || 25))),
    });
    if (status) query.set('status', status);
    return commerceRequest(`/api/commerce/recommendations/page?${query.toString()}`);
}

export function commerceApprove(recommendationId, approved) {
    return commerceRequest(`/api/commerce/recommendations/${encodeURIComponent(recommendationId)}/approve`, {
        method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ approved })
    });
}

export function commerceExplain(recommendationId) {
    return commerceRequest(`/api/commerce/recommendations/${encodeURIComponent(recommendationId)}/explain`);
}

export function commerceDecision(recommendationId, decision) {
    return commerceRequest(`/api/commerce/recommendations/${encodeURIComponent(recommendationId)}/${encodeURIComponent(decision)}`, { method: 'POST' });
}

export function commerceBulkApprove(recommendationIds) {
    return commerceRequest('/api/commerce/recommendations/bulk-approve', {
        method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ recommendationIds })
    });
}

export function commerceApply(actionId) {
    return commerceRequest(`/api/commerce/actions/${encodeURIComponent(actionId)}/apply`, { method: 'POST' });
}

export function commerceRollback(actionId) {
    return commerceRequest(`/api/commerce/actions/${encodeURIComponent(actionId)}/rollback`, { method: 'POST' });
}

export function commerceHistory() {
    return commerceRequest('/api/commerce/history');
}

export function downloadJSON(data, filename = 'hht-listings-backup.json') {
    const blob = new Blob([JSON.stringify(data, null, 2)], { type: 'application/json' });
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = filename;
    document.body.appendChild(a);
    a.click();
    document.body.removeChild(a);
    URL.revokeObjectURL(url);
}

// ---------------------------------------------------------------------------
// Inventory Workspace Client APIs
// ---------------------------------------------------------------------------

export async function inventoryCreateBatch(name = '', groupingMode = 'auto') {
    const res = await authenticatedFetch(`${baseUrl()}/api/inventory/batches`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ name, groupingMode }),
    });
    const body = await parseResponse(res);
    return body.result || body;
}

export async function inventoryListBatches() {
    const res = await authenticatedFetch(`${baseUrl()}/api/inventory/batches`);
    const body = await parseResponse(res);
    return body.result || [];
}

export async function inventoryGetBatch(batchId) {
    const res = await authenticatedFetch(`${baseUrl()}/api/inventory/batches/${encodeURIComponent(batchId)}`);
    const body = await parseResponse(res);
    return body.result || body;
}

export async function inventoryDeleteBatch(batchId) {
    const res = await authenticatedFetch(`${baseUrl()}/api/inventory/batches/${encodeURIComponent(batchId)}`, {
        method: 'DELETE',
    });
    const body = await parseResponse(res);
    return body.result || body;
}

export async function inventoryUploadBatchPhotos(batchId, files = [], photos = []) {
    if (files.length > 0) {
        const form = new FormData();
        for (const file of files) form.append('files', file);
        const res = await authenticatedFetch(`${baseUrl()}/api/inventory/batches/${encodeURIComponent(batchId)}/photos`, {
            method: 'POST',
            body: form,
        });
        const body = await parseResponse(res);
        return body.result || body;
    }
    const res = await authenticatedFetch(`${baseUrl()}/api/inventory/batches/${encodeURIComponent(batchId)}/photos`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ photos }),
    });
    const body = await parseResponse(res);
    return body.result || body;
}

export async function inventoryUpdatePhotoGrouping(batchId, { mode = 'auto', customGroups = null } = {}) {
    const res = await authenticatedFetch(`${baseUrl()}/api/inventory/batches/${encodeURIComponent(batchId)}/photos/groups`, {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ mode, customGroups }),
    });
    const body = await parseResponse(res);
    return body.result || body;
}

export async function inventoryListBatchItems(batchId) {
    const res = await authenticatedFetch(`${baseUrl()}/api/inventory/batches/${encodeURIComponent(batchId)}/items`);
    const body = await parseResponse(res);
    return body.result || [];
}

export async function inventoryListBatchPhotos(batchId) {
    const res = await authenticatedFetch(`${baseUrl()}/api/inventory/batches/${encodeURIComponent(batchId)}/photos`);
    const body = await parseResponse(res);
    return body.result || body.photos || [];
}

export async function deleteInventoryItem(itemId, allowDestructive = false) {
    const qs = allowDestructive ? '?allowDestructive=true' : '';
    const res = await authenticatedFetch(`${baseUrl()}/api/inventory/items/${encodeURIComponent(itemId)}${qs}`, {
        method: 'DELETE',
    });
    const body = await parseResponse(res);
    return body.result || body;
}

export async function inventoryMergeItems(targetItemId, sourceItemId, allowDestructive = false) {
    const res = await authenticatedFetch(`${baseUrl()}/api/inventory/items/${encodeURIComponent(targetItemId)}/merge`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ sourceItemId, allowDestructive }),
    });
    const body = await parseResponse(res);
    return body.result || body;
}

export async function inventoryAnalyzeBatch(batchId, itemIds = null) {
    const res = await authenticatedFetch(`${baseUrl()}/api/inventory/batches/${encodeURIComponent(batchId)}/analyze`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ itemIds }),
    });
    const body = await parseResponse(res);
    return body.result || body;
}

export function queueInventoryAnalysis(batchId, itemIds, retryFailed = false) {
    return commerceRequest(`/api/inventory/batches/${encodeURIComponent(batchId)}/analyze`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ itemIds, workerQueue: true, retryFailed }),
    });
}

export function inventoryDraftPreview(itemId) {
    return commerceRequest(`/api/inventory/items/${encodeURIComponent(itemId)}/draft-preview`);
}

export async function inventoryGetItem(itemId) {
    const res = await authenticatedFetch(`${baseUrl()}/api/inventory/items/${encodeURIComponent(itemId)}`);
    const body = await parseResponse(res);
    return body.result || body;
}

export async function inventoryPatchItem(itemId, patchData) {
    const res = await authenticatedFetch(`${baseUrl()}/api/inventory/items/${encodeURIComponent(itemId)}`, {
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(patchData),
    });
    const body = await parseResponse(res);
    return body.result || body;
}

export async function inventoryEnrichFromResearch(itemId, clues) {
    const res = await authenticatedFetch(`${baseUrl()}/api/inventory/items/${encodeURIComponent(itemId)}/research`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ clues }),
    });
    const body = await parseResponse(res);
    return body.result || body;
}

export async function inventoryValidateItems(itemIds) {
    const res = await authenticatedFetch(`${baseUrl()}/api/inventory/items/validate`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ itemIds }),
    });
    const body = await parseResponse(res);
    return body.result || body;
}

export async function inventoryApproveItems(itemIds) {
    const res = await authenticatedFetch(`${baseUrl()}/api/inventory/items/approve`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ itemIds }),
    });
    const body = await parseResponse(res);
    return body.result || body;
}

export async function inventorySubmitDrafts(itemIds) {
    const res = await authenticatedFetch(`${baseUrl()}/api/inventory/items/submit-drafts`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ itemIds }),
    });
    const body = await parseResponse(res);
    return body.result || body;
}

export async function inventoryGetItemSubmission(itemId) {
    const res = await authenticatedFetch(`${baseUrl()}/api/inventory/items/${encodeURIComponent(itemId)}/submission`);
    const body = await parseResponse(res);
    return body.result || body;
}

export async function inventoryExportBatchDraftCSV(batchId, itemIds = null, templateCsv = null) {
    const res = await authenticatedFetch(`${baseUrl()}/api/inventory/batches/${encodeURIComponent(batchId)}/export-draft-csv`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ itemIds, templateCsv }),
    });
    if (!res.ok) {
        const body = await parseResponse(res).catch(() => ({}));
        const err = new Error(body.error || 'Failed to export Seller Hub Draft CSV.');
        err.validationErrors = body.validationErrors || [];
        throw err;
    }
    const text = await res.text();
    triggerDownload(text, `hht_seller_hub_drafts_${batchId.slice(0, 8)}.csv`, 'text/csv');
    return text;
}

export async function downloadSellerHubDraftCSV(items, templateCsv = null) {
    const res = await authenticatedFetch(`${baseUrl()}/export/draft-csv`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ items, templateCsv }),
    });
    if (!res.ok) {
        const body = await parseResponse(res).catch(() => ({}));
        const err = new Error(body.error || 'Failed to export Seller Hub Draft CSV.');
        err.validationErrors = body.validationErrors || [];
        throw err;
    }
    const text = await res.text();
    triggerDownload(text, 'hht_seller_hub_drafts.csv', 'text/csv');
    return text;
}

// ---------------------------------------------------------------------------
// Phase 2 Inventory Workspace Additions & Contracts
// ---------------------------------------------------------------------------

export async function listInventoryBatches() {
    return inventoryListBatches();
}

export async function createInventoryBatch(name = 'New inventory', groupingMode = 'auto') {
    return inventoryCreateBatch(name, groupingMode);
}

export async function getInventoryBatch(batchId) {
    return inventoryGetBatch(batchId);
}

export async function registerInventoryPhotos(batchId, photos) {
    const res = await authenticatedFetch(`${baseUrl()}/api/inventory/batches/${encodeURIComponent(batchId)}/photos`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ photos }),
    });
    const body = await parseResponse(res);
    return body.photos || body.result || [];
}

export async function createInventoryItem(batchId, payload) {
    const res = await authenticatedFetch(`${baseUrl()}/api/inventory/batches/${encodeURIComponent(batchId)}/items`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
    });
    const body = await parseResponse(res);
    return body.item || body.result || body;
}

export async function updateInventoryItem(itemId, fields) {
    return inventoryPatchItem(itemId, fields);
}

export async function updateInventoryItemPhotos(itemId, photoIds, coverPhotoId = null) {
    const res = await authenticatedFetch(`${baseUrl()}/api/inventory/items/${encodeURIComponent(itemId)}/photos`, {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ photoIds, coverPhotoId }),
    });
    const body = await parseResponse(res);
    return body.item || body.result || body;
}

export async function applyInventoryAnalysis(itemId, listing, provenance = {}, analysisJobId = '') {
    const res = await authenticatedFetch(`${baseUrl()}/api/inventory/items/${encodeURIComponent(itemId)}/analysis`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ listing, provenance, analysisJobId }),
    });
    const body = await parseResponse(res);
    return body.item || body.result || body;
}

export async function approveInventoryItem(itemId) {
    const res = await authenticatedFetch(`${baseUrl()}/api/inventory/items/${encodeURIComponent(itemId)}/approve`, {
        method: 'POST',
    });
    const body = await parseResponse(res);
    return body.item || body.result || body;
}

export async function revokeInventoryItemApproval(itemId) {
    const res = await authenticatedFetch(`${baseUrl()}/api/inventory/items/${encodeURIComponent(itemId)}/approve`, {
        method: 'DELETE',
    });
    const body = await parseResponse(res);
    return body.item || body.result || body;
}

export async function proposeInventoryGroups(batchId) {
    const res = await authenticatedFetch(`${baseUrl()}/api/inventory/batches/${encodeURIComponent(batchId)}/group-proposals`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
    });
    const body = await parseResponse(res);
    return body.proposal || body.result || body;
}

export async function latestInventoryGroupProposal(batchId) {
    const res = await authenticatedFetch(`${baseUrl()}/api/inventory/batches/${encodeURIComponent(batchId)}/group-proposals`);
    const body = await parseResponse(res);
    return body.proposal || body.result || body;
}

export async function startInventoryReanalysis(itemId, sellerDefaults = {}) {
    const res = await authenticatedFetch(`${baseUrl()}/api/inventory/items/${encodeURIComponent(itemId)}/reanalysis`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ sellerDefaults }),
    });
    const body = await parseResponse(res);
    return body.result || body;
}

export async function inventoryReanalysisStatus(itemId) {
    const res = await authenticatedFetch(`${baseUrl()}/api/inventory/items/${encodeURIComponent(itemId)}/reanalysis`);
    const body = await parseResponse(res);
    return body.result || body;
}
