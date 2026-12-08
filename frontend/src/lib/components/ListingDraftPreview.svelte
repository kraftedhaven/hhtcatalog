<script>
    import { createEventDispatcher } from "svelte";
    import { inventoryDraftPreview } from "$lib/api";
    import { reviewAspectId } from "$lib/ebay.js";
    import {
        formatCompactPriceEvidence,
        getMarketPricingEvidence,
        getOpeningReviewAction,
        getPhotoTagReadings,
        getUncertainFieldAlerts,
        getVisibleConditionIssues,
    } from "$lib/workspace-helpers.js";

    export let item;
    export let revision;
    export let hasEdits = false;
    export let provenance = {};

    const dispatch = createEventDispatcher();
    let preview = null;
    let loading = false;
    let error = "";
    let request = 0;

    const fieldTargets = {
        Title: "review-title",
        Description: "review-description",
        "Category ID": "review-category",
        Price: "review-price",
        Quantity: "review-quantity",
        "Condition ID": "review-condition",
        "Condition description": "review-condition-note",
        "Item photo URL": "review-photos",
    };

    const CONDITION_LABELS = {
        "1000": "1000 · New with tags",
        "1500": "1500 · New without tags",
        "3000": "3000 · Pre-owned",
        "4000": "4000 · Very Good",
        "5000": "5000 · Good",
        "6000": "6000 · Acceptable",
    };

    function arrangePhotoRecords(raw) {
        const hasExplicitCover = raw.some((p) => Boolean(p.isCover));
        const arranged = hasExplicitCover
            ? [...raw].sort((a, b) => Number(Boolean(b.isCover)) - Number(Boolean(a.isCover)))
            : raw;
        return arranged
            .map((p, idx) => ({
                id: p.id || "",
                url: p.storageUrl || p.previewUrl || "",
                filename: p.originalFilename || `Photo ${idx + 1}`,
                isCover: hasExplicitCover ? Boolean(p.isCover) : idx === 0,
                position: idx,
            }))
            .filter((p) => p.url);
    }

    function fallbackUrlPhotos(previewFields, pic) {
        const previewUrlStr = previewFields?.find(([field]) => field === "Item photo URL")?.[1];
        return String(previewUrlStr || pic || "")
            .split(/[\s|]+/)
            .filter((url) => url.startsWith("https://"))
            .map((url, idx) => ({
                id: "",
                url,
                filename: `Photo ${idx + 1}`,
                isCover: idx === 0,
                position: idx,
            }));
    }

    function buildOrderedPhotos(previewObj, currentItem) {
        const raw = previewObj?.photos?.length ? previewObj.photos : (currentItem?.photos || []);
        if (raw.length > 0) return arrangePhotoRecords(raw);
        return fallbackUrlPhotos(previewObj?.fields, currentItem?.pic);
    }

    function conditionLabel(cid) {
        return CONDITION_LABELS[String(cid || "")] || `Condition ${cid || "Unset"}`;
    }

    function focusPriceInput() {
        document.getElementById("review-price")?.focus();
    }

    async function refresh(itemId, _revision) {
        if (!itemId) return;
        const pending = ++request;
        preview = null;
        error = "";
        loading = true;
        try {
            const result = await inventoryDraftPreview(itemId);
            if (pending === request) preview = result;
        } catch (err) {
            if (pending === request) error = err.message;
        } finally {
            if (pending === request) loading = false;
        }
    }

    $: previewItemId = item?.inventoryItemId || "";
    $: refresh(previewItemId, revision);
    $: wrappedItem = {
        id: previewItemId,
        listing: item,
        provenance: provenance || {},
        photos: item.photos || preview?.photos || [],
    };
    $: orderedPhotos = buildOrderedPhotos(preview, item);
    $: coverPhoto = orderedPhotos[0] || null;
    $: secondaryPhotos = orderedPhotos.slice(1);
    $: evidence = getMarketPricingEvidence({ listing: item });
    $: priceEvidenceLine = formatCompactPriceEvidence(evidence);
    $: uncertainAlerts = getUncertainFieldAlerts(wrappedItem);
    $: openingAction = getOpeningReviewAction(wrappedItem, evidence, uncertainAlerts);
    $: tagReadings = getPhotoTagReadings(wrappedItem);
    $: conditionIssues = getVisibleConditionIssues(wrappedItem);
    $: ebayDataNeeded = preview?.ebayDataNeeded || {
        pricing: evidence.hasMarketEvidence ? [] : ["Live sold & active comparables (requires eBay Browse / Sold Comps credentials)"],
        category: preview?.taxonomyAvailable ? [] : ["Live eBay leaf category & required specifics (EBAY_TAXONOMY_ENABLED=true)"],
    };
</script>

<section class="panel review-overview" aria-label="Listing review overview">
    <div class="overview-head">
        <h2>Review Listing</h2>
        <details class="jump-drawer">
            <summary>Jump to field</summary>
            <nav aria-label="Edit listing fields">
                {#each Object.entries(fieldTargets) as [label, id]}
                    <a href={"#" + id}>{label === "Item photo URL" ? "Photos" : label}</a>
                {/each}
                <a href="#review-specifics">Item specifics</a>
                <a href="#review-policies">eBay policies</a>
            </nav>
        </details>
    </div>

    <section class="opening-card" aria-label="Opening review summary">
        <div id="review-photos" class="opening-cover-row">
            {#if coverPhoto}
                <div class="cover-box">
                    <img src={coverPhoto.url} alt="Primary eBay cover" class="cover-img" />
                </div>
                <div class="cover-side">
                    <div class="cover-meta">
                        <span class="pill ok">Cover #1 · {coverPhoto.filename}</span>
                        {#if preview?.coverConfirmedBySeller}
                            <span class="pill ok">Confirmed</span>
                        {:else if preview?.suggestedCoverReason}
                            <span class="pill info">Suggested cover</span>
                        {/if}
                    </div>
                    {#if secondaryPhotos.length}
                        <div class="mini-thumbs" aria-label="Alternate photos">
                            {#each secondaryPhotos as photo, idx}
                                <div class="mini-thumb">
                                    <img src={photo.url} alt={"Listing photo " + (idx + 2)} loading="lazy" />
                                    <div class="mini-thumb-actions">
                                        <span>#{idx + 2}</span>
                                        {#if photo.id}
                                            <button
                                                type="button"
                                                class="make-cover-btn"
                                                on:click={() => dispatch("chooseCover", photo.id)}
                                            >
                                                Make cover
                                            </button>
                                        {/if}
                                    </div>
                                </div>
                            {/each}
                        </div>
                    {:else}
                        <p class="muted-note">1 photo attached to this item.</p>
                    {/if}
                </div>
            {:else if !loading && !error}
                <p class="muted-note">Add photos to this item in the Inventory Workspace.</p>
            {/if}
        </div>

        <label class="opening-field" for="review-title">
            <span class="opening-label">
                <span>Title</span>
                <em>{String(item.title || "").length}/80</em>
            </span>
            <input
                id="review-title"
                bind:value={item.title}
                maxlength="80"
                placeholder="Confirmed brand, item type, size, color"
            />
        </label>

        <div class="opening-price-box" aria-label="Price and supporting evidence">
            <label class="opening-label" for="review-price">
                <span>Price ($)</span>
                <span class="price-evidence-inline">{priceEvidenceLine}</span>
            </label>
            <div class="price-input-row">
                <input
                    id="review-price"
                    bind:value={item.price}
                    inputmode="decimal"
                    placeholder="Enter fixed price (e.g. 24.00)"
                />
                {#if evidence.aiEstimatedPrice && Number(item.price) !== evidence.aiEstimatedPrice}
                    <button
                        type="button"
                        class="chip-btn"
                        on:click={() => dispatch("applySuggestion", { field: "price", value: evidence.aiEstimatedPrice.toFixed(2) })}
                    >
                        Use "${evidence.aiEstimatedPrice.toFixed(2)}"
                    </button>
                {/if}
            </div>
        </div>

        <div
            id="first-fix-card"
            class="first-fix-card"
            class:ready={openingAction.status === "ready"}
            aria-label="First thing to fix"
        >
            {#if openingAction.status === "fix"}
                <div class="first-fix-head">
                    <span class="fix-tag">First to fix</span>
                    <strong>{openingAction.label}</strong>
                    {#if openingAction.photoLabel}<span class="pill info">{openingAction.photoLabel}</span>{/if}
                    {#if openingAction.remainingFixes > 0}
                        <span class="more-fixes">+{openingAction.remainingFixes} more</span>
                    {/if}
                </div>
                <p class="fix-reason">{openingAction.reason}</p>
                <div class="call-actions">
                    {#if openingAction.suggestedValue}
                        <button
                            type="button"
                            class="chip-btn"
                            on:click={() => dispatch("applySuggestion", { field: openingAction.field, value: openingAction.suggestedValue })}
                        >
                            Use "{openingAction.suggestedLabel}"
                        </button>
                    {/if}
                    {#if openingAction.alternativeValue && openingAction.alternativeValue !== openingAction.suggestedValue}
                        <button
                            type="button"
                            class="chip-btn"
                            on:click={() => dispatch("applySuggestion", { field: openingAction.field, value: openingAction.alternativeValue })}
                        >
                            Use "{openingAction.alternativeLabel}"
                        </button>
                    {/if}
                    {#if openingAction.canKeepBlank}
                        <button
                            type="button"
                            class="chip-btn ghost-chip"
                            on:click={() => dispatch("applySuggestion", { field: openingAction.field, value: "" })}
                        >
                            Leave blank
                        </button>
                    {/if}
                    {#if openingAction.targetId === "review-price"}
                        <button type="button" class="inline-link-btn" on:click={focusPriceInput}>Enter Price</button>
                    {:else if openingAction.targetId}
                        <a href={"#" + openingAction.targetId}>{openingAction.jumpLabel}</a>
                    {/if}
                </div>
            {:else}
                <div class="first-fix-head">
                    <span class="pill ok">{openingAction.label}</span>
                </div>
                <p class="fix-reason">{openingAction.reason}</p>
            {/if}
        </div>
    </section>

    <section class="glance-card" aria-label="Listing at a glance">
        <h3>Listing at a glance</h3>
        <dl>
            <dt>Category</dt>
            <dd>{item.categoryName ? `${item.categoryName} (${item.cat})` : (item.cat || "Needs category")}</dd>
            <dt>Condition</dt>
            <dd>{conditionLabel(item.cid)}{item.cnote ? ` — ${item.cnote}` : ""}</dd>
            <dt class="desc-term">Description</dt>
            <dd class="desc-preview">{@html item.desc || "<p><em>No description generated yet.</em></p>"}</dd>
        </dl>
    </section>

    {#if uncertainAlerts.length || conditionIssues.length || tagReadings.length}
        <section class="judgment-card" aria-label="Needs your call">
            <h3>{uncertainAlerts.length ? "Needs your call" : "Observed tag & condition evidence"}</h3>
            {#if uncertainAlerts.length}
                <p class="muted-note">Uncertain values stay blank until you tap a suggestion or type your value.</p>
                <div class="call-list">
                    {#each uncertainAlerts as alert}
                        <div class="call-item">
                            <div class="call-header">
                                <strong>{alert.label}</strong>
                                {#if alert.photoLabel}<span class="pill info">{alert.photoLabel}</span>{/if}
                            </div>
                            <p>{alert.reason}</p>
                            <div class="call-actions">
                                {#if alert.suggestedValue}
                                    <button
                                        type="button"
                                        class="chip-btn"
                                        on:click={() => dispatch("applySuggestion", { field: alert.field, value: alert.suggestedValue })}
                                    >
                                        Use "{alert.suggestedLabel || alert.suggestedValue}"
                                    </button>
                                {/if}
                                {#if alert.alternativeValue && alert.alternativeValue !== alert.suggestedValue}
                                    <button
                                        type="button"
                                        class="chip-btn"
                                        on:click={() => dispatch("applySuggestion", { field: alert.field, value: alert.alternativeValue })}
                                    >
                                        Use "{alert.alternativeLabel || alert.alternativeValue}"
                                    </button>
                                {/if}
                                <a href={"#" + alert.targetId}>Edit {alert.label}</a>
                            </div>
                        </div>
                    {/each}
                </div>
            {/if}

            {#if tagReadings.length}
                <div class="tag-summary">
                    <strong>Tag readings ({tagReadings.length})</strong>
                    {#each tagReadings as tag}
                        <p class="tag-line">
                            <span>{tag.tagType}:</span> <code>{tag.rawText}</code>
                            {#if tag.photoLabel}<small>({tag.photoLabel})</small>{/if}
                        </p>
                    {/each}
                </div>
            {/if}

            {#if conditionIssues.length}
                <div class="issue-summary">
                    <strong>Visible condition issues ({conditionIssues.length})</strong>
                    {#each conditionIssues as iss}
                        <p>
                            <span class="pill warn">{iss.severity}</span>
                            {iss.location ? `${iss.location}: ` : ""}{iss.issue}
                            {#if iss.photoLabel}<small>({iss.photoLabel})</small>{/if}
                            <a href="#review-condition-note">Edit note</a>
                        </p>
                    {/each}
                </div>
            {/if}
        </section>
    {/if}

    <section aria-label="Pricing evidence">
        <h3>Pricing evidence &amp; eBay data</h3>
        {#if evidence.soldCount}
            <p>{evidence.soldCount} sold comparables · ${evidence.soldLow.toFixed(2)}–${evidence.soldHigh.toFixed(2)}</p>
        {/if}
        {#if evidence.activeCount}
            <p>{evidence.activeCount} active listings · ${evidence.activeLow.toFixed(2)}–${evidence.activeHigh.toFixed(2)}</p>
        {/if}
        {#if evidence.aiEstimatedPrice}
            <p><strong>Photo-based price estimate:</strong> ${evidence.aiEstimatedPrice.toFixed(2)}{evidence.hasMarketEvidence ? "" : " (no live eBay comps yet)"}</p>
        {/if}
        {#if evidence.marketMessage}
            <p class="pill warn">{evidence.marketMessage}</p>
        {/if}
        {#if item.pricingRecommendation?.comparableQuery}<p>Search terms: {item.pricingRecommendation.comparableQuery}</p>{/if}

        {#if ebayDataNeeded.pricing?.length || ebayDataNeeded.category?.length}
            <div class="ebay-gap-box">
                <strong>Needs real eBay data:</strong>
                <ul>
                    {#each [...(ebayDataNeeded.pricing || []), ...(ebayDataNeeded.category || [])] as gap}
                        <li>{gap}</li>
                    {/each}
                </ul>
            </div>
        {/if}
        <a href="#review-price">Edit price</a>
    </section>

    <section id="review-policies">
        <h3>eBay policies</h3>
        {#if preview?.missingPolicies.length}
            <p class="muted-note">Sandbox / unconfigured Inventory API settings (set in Heroku Config Vars only when direct Inventory API publishing is enabled):</p>
            <ul>
                {#each preview.missingPolicies as policy}
                    <li>{policy.label} <code>{policy.setting}</code></li>
                {/each}
            </ul>
        {:else if preview}
            <p>Shipping, payment, return policy IDs and inventory location are configured.</p>
        {/if}
        <p>Seller Hub CSV drafts select business policies in eBay before publishing.</p>
    </section>

    <section aria-label="Saved Seller Hub draft preview">
        <h3>Seller Hub draft preview</h3>
        {#if hasEdits}<p role="status" class="pill warn">Unsaved edits — tap Approve &amp; Next or Save to update preview.</p>{/if}
        {#if loading}
            <p role="status">Loading saved draft preview…</p>
        {:else if error}
            <p role="alert">{error}</p>
            <button type="button" on:click={() => refresh(previewItemId, revision)}>Retry preview</button>
        {:else if preview}
            {#if preview.issues.length}
                <ul class="review-issues">
                    {#each preview.issues as issue}
                        <li><a href={"#" + (fieldTargets[issue.field] || reviewAspectId(issue.field))}>{issue.message}</a></li>
                    {/each}
                </ul>
            {:else}
                <p class="pill ok">Saved draft preview matches Seller Hub Create Drafts schema.</p>
            {/if}
            {#if !preview.taxonomyAvailable}<p class="muted-note">Live eBay taxonomy is off in this environment; verify category ID &amp; required specifics once eBay keys are connected.</p>{/if}
            <dl>
                {#each preview.fields as [name, value]}
                    {#if ["Title", "Category ID", "Price", "Condition ID", "Item photo URL"].includes(name)}
                        <dt>{name}</dt><dd>{value || "Empty"}</dd>
                    {/if}
                {/each}
            </dl>
            <details>
                <summary>Show exact draft fields and CSV</summary>
                <dl>
                    {#each preview.fields as [name, value]}
                        <dt>{name}</dt><dd>{value || "Empty"}</dd>
                    {/each}
                </dl>
                <pre>{preview.csv}</pre>
            </details>
        {/if}
    </section>

    <ol class="draft-steps">
        <li><strong>Submit draft</strong><p>Send the saved CSV to Seller Hub to create an unpublished draft. Disabled during development.</p></li>
        <li><strong>Publish listing</strong><p>Publishing makes the completed draft live. This step is disabled in HHTCatalog.</p></li>
    </ol>
</section>

<style>
    .review-overview { display: grid; gap: .85rem; min-width: 0; overflow-wrap: anywhere; }
    .overview-head { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: .4rem; }
    h2, h3 { font-weight: 700; margin: 0; }
    h2 { font-size: 1.05rem; }
    section { display: grid; gap: .45rem; min-width: 0; }
    .jump-drawer summary { cursor: pointer; font-size: .82rem; font-weight: 700; color: #1d4ed8; }
    .jump-drawer nav { display: flex; flex-wrap: wrap; gap: .2rem .65rem; margin-top: .35rem; }
    .jump-drawer nav a { min-height: 36px; display: inline-flex; align-items: center; font-size: .84rem; }
    a { text-decoration: underline; }
    .muted-note { color: #475569; font-size: .84rem; margin: 0; }
    .pill { display: inline-block; width: fit-content; max-width: 100%; font-size: .74rem; font-weight: 700; padding: .12rem .45rem; border-radius: 999px; border: 1px solid #cbd5e1; background: #f8fafc; color: #0f172a; }
    .pill.ok { background: #dcfce7; border-color: #86efac; color: #166534; }
    .pill.info { background: #dbeafe; border-color: #93c5fd; color: #1e40af; }
    .pill.warn { background: #fef3c7; border-color: #fcd34d; color: #92400e; }

    .opening-card { display: grid; gap: .55rem; padding: .65rem; border: 1px solid #cbd5e1; border-radius: .65rem; background: #f8fafc; }
    .opening-cover-row { display: grid; grid-template-columns: 104px minmax(0, 1fr); gap: .6rem; align-items: start; }
    .cover-box { width: 104px; height: 104px; border: 1px solid #cbd5e1; border-radius: .5rem; background: #ffffff; display: flex; align-items: center; justify-content: center; overflow: hidden; }
    .cover-img { width: 100%; height: 100%; object-fit: cover; display: block; }
    .cover-side { display: grid; gap: .35rem; min-width: 0; }
    .cover-meta { display: flex; flex-wrap: wrap; align-items: center; gap: .25rem; }
    .mini-thumbs { display: flex; flex-wrap: wrap; gap: .35rem; }
    .mini-thumb { display: flex; align-items: center; gap: .35rem; padding: .2rem .35rem; border: 1px solid #cbd5e1; border-radius: .45rem; background: #ffffff; }
    .mini-thumb img { width: 42px; height: 42px; object-fit: cover; border-radius: .3rem; background: #f1f5f9; flex-shrink: 0; }
    .mini-thumb-actions { display: grid; gap: .15rem; font-size: .72rem; color: #475569; }
    .make-cover-btn { min-height: 28px; padding: .15rem .45rem; font-size: .72rem; font-weight: 700; border-radius: 999px; border: 1px solid #2563eb; background: #eff6ff; color: #1d4ed8; cursor: pointer; }

    .opening-field, .opening-price-box { display: grid; gap: .22rem; min-width: 0; }
    .opening-label { display: flex; flex-wrap: wrap; align-items: baseline; justify-content: space-between; gap: .35rem; font-size: .74rem; font-weight: 800; text-transform: uppercase; color: #334155; }
    .opening-label em { font-style: normal; font-weight: 600; color: #64748b; text-transform: none; }
    .price-evidence-inline { font-size: .74rem; font-weight: 600; text-transform: none; color: #0f172a; }
    .opening-field input, .price-input-row input { width: 100%; min-width: 0; min-height: 38px; padding: .4rem .55rem; border: 1px solid #94a3b8; border-radius: .45rem; background: #ffffff; color: #0f172a; font-size: 16px; }
    .price-input-row { display: flex; flex-wrap: wrap; gap: .4rem; align-items: center; }
    .price-input-row input { flex: 1 1 130px; }

    .first-fix-card { display: grid; gap: .3rem; padding: .55rem .65rem; border-radius: .55rem; border: 1px solid #f59e0b; background: #fffbeb; }
    .first-fix-card.ready { border-color: #22c55e; background: #f0fdf4; }
    .first-fix-head { display: flex; flex-wrap: wrap; align-items: center; gap: .35rem; font-size: .86rem; }
    .fix-tag { font-size: .7rem; font-weight: 800; text-transform: uppercase; padding: .1rem .4rem; border-radius: 999px; background: #fef3c7; border: 1px solid #f59e0b; color: #92400e; }
    .more-fixes { margin-left: auto; font-size: .74rem; font-weight: 700; color: #92400e; }
    .fix-reason { margin: 0; font-size: .8rem; color: #1e293b; line-height: 1.3; }
    .inline-link-btn { min-height: 32px; padding: .15rem .45rem; border: 0; background: transparent; color: #1d4ed8; text-decoration: underline; font-size: .8rem; font-weight: 700; cursor: pointer; }

    .glance-card, .judgment-card, .ebay-gap-box { padding: .75rem; border-radius: .6rem; border: 1px solid #cbd5e1; background: #f8fafc; display: grid; gap: .5rem; }
    .judgment-card { background: #fffbeb; border-color: #fcd34d; }
    .ebay-gap-box { background: #f8fafc; font-size: .88rem; }
    .ebay-gap-box ul { margin: 0; padding-inline-start: 1.2rem; }
    .call-list { display: grid; gap: .5rem; }
    .call-item { background: #ffffff; border: 1px solid #fde68a; border-radius: .5rem; padding: .55rem; display: grid; gap: .35rem; }
    .call-header, .call-actions { display: flex; flex-wrap: wrap; align-items: center; gap: .4rem; }
    .chip-btn { min-height: 36px; padding: .28rem .65rem; border-radius: 999px; border: 1px solid #b45309; background: #fef3c7; color: #78350f; font-weight: 700; font-size: .82rem; cursor: pointer; }
    .chip-btn.ghost-chip { border-color: #94a3b8; background: #ffffff; color: #334155; }
    .tag-line { margin: 0; font-size: .85rem; overflow-wrap: anywhere; }
    .review-issues, .draft-steps { padding-inline-start: 1.4rem; }
    .review-issues { list-style: disc; }
    .draft-steps { display: grid; gap: .6rem; list-style: decimal; }
    dl { display: grid; grid-template-columns: minmax(96px, auto) minmax(0, 1fr); gap: .5rem .65rem; margin-block: .5rem; min-width: 0; }
    dt { font-weight: 600; white-space: nowrap; }
    .glance-card .desc-term, .glance-card .desc-preview { grid-column: 1 / -1; }
    .glance-card .desc-preview { padding-left: .25rem; }
    dd, pre { min-width: 0; max-width: 100%; white-space: pre-wrap; overflow-wrap: anywhere; word-break: break-word; margin: 0; }
    .desc-preview :global(ul) { margin: .25rem 0; padding-inline-start: 1.2rem; }
    pre { padding: .6rem; background: #f1f5f9; }
</style>
