<script>
    import { createEventDispatcher } from "svelte";
    import { inventoryDraftPreview } from "$lib/api";
    import { reviewAspectId } from "$lib/ebay.js";
    import {
        getMarketPricingEvidence,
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

    $: refresh(item.inventoryItemId, revision);
    $: wrappedItem = {
        id: item.inventoryItemId,
        listing: item,
        provenance: provenance || {},
        photos: item.photos || preview?.photos || [],
    };
    $: orderedPhotos = (() => {
        const raw = preview?.photos?.length ? preview.photos : (item.photos || []);
        if (raw.length > 0) {
            const hasExplicitCover = raw.some((p) => Boolean(p.isCover));
            const arranged = hasExplicitCover
                ? [...raw].sort((a, b) => Number(Boolean(b.isCover)) - Number(Boolean(a.isCover)))
                : raw;
            return arranged.map((p, idx) => ({
                id: p.id || "",
                url: p.storageUrl || p.previewUrl || "",
                filename: p.originalFilename || `Photo ${idx + 1}`,
                isCover: hasExplicitCover ? Boolean(p.isCover) : idx === 0,
                position: idx,
            })).filter((p) => p.url);
        }
        return String(preview?.fields.find(([field]) => field === "Item photo URL")?.[1] || item.pic || "")
            .split(/[\s|]+/)
            .filter((url) => url.startsWith("https://"))
            .map((url, idx) => ({ id: "", url, filename: `Photo ${idx + 1}`, isCover: idx === 0, position: idx }));
    })();
    $: coverPhoto = orderedPhotos[0] || null;
    $: evidence = getMarketPricingEvidence({ listing: item });
    $: uncertainAlerts = getUncertainFieldAlerts(wrappedItem);
    $: tagReadings = getPhotoTagReadings(wrappedItem);
    $: conditionIssues = getVisibleConditionIssues(wrappedItem);
    $: ebayDataNeeded = preview?.ebayDataNeeded || {
        pricing: evidence.hasMarketEvidence ? [] : ["Live sold & active comparables (requires eBay Browse / Sold Comps credentials)"],
        category: preview?.taxonomyAvailable ? [] : ["Live eBay leaf category & required specifics (EBAY_TAXONOMY_ENABLED=true)"],
    };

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

    function conditionLabel(cid) {
        const labels = {
            "1000": "1000 · New with tags",
            "1500": "1500 · New without tags",
            "3000": "3000 · Pre-owned",
            "4000": "4000 · Very Good",
            "5000": "5000 · Good",
            "6000": "6000 · Acceptable",
        };
        return labels[String(cid || "")] || `Condition ${cid || "Unset"}`;
    }
</script>

<section class="panel review-overview" aria-label="Listing review overview">
    <h2>Review Listing</h2>
    <nav aria-label="Edit listing fields">
        {#each Object.entries(fieldTargets) as [label, id]}
            <a href={"#" + id}>{label === "Item photo URL" ? "Photos" : label}</a>
        {/each}
        <a href="#review-specifics">Item specifics</a>
        <a href="#review-policies">eBay policies</a>
    </nav>

    <section id="review-photos">
        <div class="section-row">
            <h3>Photos ({orderedPhotos.length})</h3>
            {#if preview?.coverConfirmedBySeller}
                <span class="pill ok">Cover confirmed by you</span>
            {:else if preview?.suggestedCoverReason}
                <span class="pill info">Suggested cover first</span>
            {/if}
        </div>
        {#if preview?.suggestedCoverReason}
            <p class="muted-note">{preview.suggestedCoverReason}</p>
        {/if}
        {#if coverPhoto}
            <div class="cover-hero">
                <img src={coverPhoto.url} alt="Primary eBay cover" class="cover-img" />
                <div class="cover-meta">
                    <span class="pill ok">Cover #1 · {coverPhoto.filename}</span>
                    {#if orderedPhotos.length > 1}
                        <small>Tap "Make cover" on any photo below to swap the main thumbnail.</small>
                    {/if}
                </div>
            </div>
            {#if orderedPhotos.length > 1}
                <div class="review-photos">
                    {#each orderedPhotos as photo, position}
                        <div class="thumb-card" class:active={position === 0}>
                            <img src={photo.url} alt={"Listing photo " + (position + 1)} loading="lazy" />
                            <div class="thumb-footer">
                                <span>#{position + 1}</span>
                                {#if position > 0 && photo.id}
                                    <button
                                        type="button"
                                        class="make-cover-btn"
                                        on:click={() => dispatch("chooseCover", photo.id)}
                                    >
                                        Make cover
                                    </button>
                                {:else if position === 0}
                                    <span class="cover-label">Cover</span>
                                {/if}
                            </div>
                        </div>
                    {/each}
                </div>
            {/if}
        {:else if !loading && !error}
            <p>Add photos to this item in the Inventory Workspace.</p>
        {/if}
    </section>

    <section class="glance-card" aria-label="Listing at a glance">
        <h3>Listing at a glance</h3>
        <dl>
            <dt>Title</dt>
            <dd>{item.title || "Needs title"}</dd>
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
            {/if}

            {#if uncertainAlerts.length}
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
            <p>Set the missing Inventory API values in the Heroku app’s Config Vars.</p>
            <ul>
                {#each preview.missingPolicies as policy}
                    <li>{policy.label} <code>{policy.setting}</code></li>
                {/each}
            </ul>
        {:else if preview}
            <p>Shipping, payment, return policy IDs and inventory location are configured.</p>
        {/if}
        <p>Seller Hub business policies are selected in eBay before publishing.</p>
    </section>

    <section aria-label="Saved Seller Hub draft preview">
        <h3>Seller Hub draft preview</h3>
        {#if hasEdits}<p role="status" class="pill warn">Unsaved edits — tap Approve &amp; Next or Save to update preview.</p>{/if}
        {#if loading}
            <p role="status">Loading saved draft preview…</p>
        {:else if error}
            <p role="alert">{error}</p>
            <button type="button" on:click={() => refresh(item.inventoryItemId, revision)}>Retry preview</button>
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
    .review-overview { display: grid; gap: 1rem; min-width: 0; overflow-wrap: anywhere; }
    h2, h3 { font-weight: 700; margin: 0; }
    h2 { font-size: 1.25rem; }
    section { display: grid; gap: .45rem; min-width: 0; }
    .section-row { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: .4rem; }
    nav { display: flex; flex-wrap: wrap; gap: .25rem .75rem; }
    nav a { min-height: 44px; display: inline-flex; align-items: center; }
    a { text-decoration: underline; }
    .muted-note { color: #475569; font-size: .88rem; margin: 0; }
    .pill { display: inline-block; width: fit-content; max-width: 100%; font-size: .78rem; font-weight: 700; padding: .15rem .5rem; border-radius: 999px; border: 1px solid #cbd5e1; background: #f8fafc; color: #0f172a; }
    .pill.ok { background: #dcfce7; border-color: #86efac; color: #166534; }
    .pill.info { background: #dbeafe; border-color: #93c5fd; color: #1e40af; }
    .pill.warn { background: #fef3c7; border-color: #fcd34d; color: #92400e; }
    .cover-hero { display: grid; gap: .4rem; padding: .5rem; border: 1px solid #cbd5e1; border-radius: .6rem; background: #f8fafc; }
    .cover-img { width: 100%; max-height: 260px; object-fit: contain; border-radius: .4rem; background: #ffffff; }
    .cover-meta { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: .35rem; font-size: .82rem; color: #475569; }
    .review-photos { display: grid; grid-template-columns: repeat(auto-fit, minmax(110px, 1fr)); gap: .5rem; }
    .thumb-card { display: grid; gap: .3rem; padding: .35rem; border: 1px solid #cbd5e1; border-radius: .5rem; background: #ffffff; }
    .thumb-card.active { border-color: #2563eb; box-shadow: 0 0 0 1px #2563eb; }
    .thumb-card img { width: 100%; height: 92px; object-fit: cover; border-radius: .35rem; background: #f1f5f9; }
    .thumb-footer { display: flex; align-items: center; justify-content: space-between; gap: .35rem; font-size: .78rem; }
    .cover-label { font-weight: 700; color: #1d4ed8; }
    .make-cover-btn { min-height: 36px; padding: .2rem .55rem; font-size: .76rem; font-weight: 700; border-radius: 999px; border: 1px solid #2563eb; background: #eff6ff; color: #1d4ed8; cursor: pointer; }
    .glance-card, .judgment-card, .ebay-gap-box { padding: .75rem; border-radius: .6rem; border: 1px solid #cbd5e1; background: #f8fafc; display: grid; gap: .5rem; }
    .judgment-card { background: #fffbeb; border-color: #fcd34d; }
    .ebay-gap-box { background: #f8fafc; font-size: .88rem; }
    .ebay-gap-box ul { margin: 0; padding-inline-start: 1.2rem; }
    .call-list { display: grid; gap: .5rem; }
    .call-item { background: #ffffff; border: 1px solid #fde68a; border-radius: .5rem; padding: .55rem; display: grid; gap: .35rem; }
    .call-header, .call-actions { display: flex; flex-wrap: wrap; align-items: center; gap: .45rem; }
    .chip-btn { min-height: 40px; padding: .35rem .75rem; border-radius: 999px; border: 1px solid #b45309; background: #fef3c7; color: #78350f; font-weight: 700; font-size: .85rem; cursor: pointer; }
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
