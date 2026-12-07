<script>
    import { inventoryDraftPreview } from "$lib/api";
    import { reviewAspectId } from "$lib/ebay.js";
    import { getMarketPricingEvidence } from "$lib/workspace-helpers.js";

    export let item;
    export let revision;
    export let hasEdits = false;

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
    $: photoUrls = String(preview?.fields.find(([field]) => field === "Item photo URL")?.[1] || "")
        .split("|").filter((url) => url.startsWith("https://"));
    $: evidence = getMarketPricingEvidence({ listing: item });

    async function refresh(itemId, _revision) {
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
        <h3>Photos</h3>
        {#if photoUrls.length}
            <div class="review-photos">
                {#each photoUrls as url, position}
                    <img src={url} alt={"Listing photo " + (position + 1)} loading="lazy" />
                {/each}
            </div>
        {:else if !loading && !error}
            <p>Add photos to this item in the Inventory Workspace.</p>
        {/if}
    </section>

    <section aria-label="Pricing evidence">
        <h3>Pricing evidence</h3>
        {#if evidence.soldCount}
            <p>{evidence.soldCount} sold comparables · ${evidence.soldLow.toFixed(2)}–${evidence.soldHigh.toFixed(2)}</p>
        {/if}
        {#if evidence.activeCount}
            <p>{evidence.activeCount} active listings · ${evidence.activeLow.toFixed(2)}–${evidence.activeHigh.toFixed(2)}</p>
        {/if}
        {#if evidence.marketMessage}
            <p>{evidence.marketMessage}</p>
        {/if}
        {#if evidence.aiEstimatedPrice && !evidence.hasMarketEvidence}
            <p>Photo-based estimate ${evidence.aiEstimatedPrice.toFixed(2)}</p>
        {/if}
        {#if item.pricingRecommendation?.comparableQuery}<p>Search terms: {item.pricingRecommendation.comparableQuery}</p>{/if}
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

    <section>
        <h3>Seller Hub draft preview</h3>
        {#if hasEdits}<p role="status">Save your changes to update the preview.</p>{/if}
        {#if loading}
            <p role="status">Loading saved draft preview…</p>
        {:else if error}
            <p role="alert">{error}</p>
            <button type="button" on:click={() => refresh(item.inventoryItemId)}>Retry preview</button>
        {:else if preview}
            {#if preview.issues.length}
                <ul class="review-issues">
                    {#each preview.issues as issue}
                        <li><a href={"#" + (fieldTargets[issue.field] || reviewAspectId(issue.field))}>{issue.message}</a></li>
                    {/each}
                </ul>
            {/if}
            {#if !preview.taxonomyAvailable}<p>Required item specifics could not be verified. Check the category in the editor.</p>{/if}
            <dl>
                {#each preview.fields as [name, value]}
                    {#if ["Title", "Category ID", "Price", "Condition ID"].includes(name)}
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
    h2, h3 { font-weight: 700; }
    h2 { font-size: 1.25rem; }
    section { display: grid; gap: .4rem; }
    nav { display: flex; flex-wrap: wrap; gap: .25rem .75rem; }
    nav a { min-height: 44px; display: inline-flex; align-items: center; }
    a { text-decoration: underline; }
    .review-issues, .draft-steps { padding-inline-start: 1.4rem; }
    .review-issues { list-style: disc; }
    .draft-steps { display: grid; gap: .6rem; list-style: decimal; }
    .review-photos { display: grid; grid-template-columns: repeat(auto-fit, minmax(82px, 1fr)); gap: .5rem; }
    img { width: 100%; height: min(28vw, 200px); object-fit: contain; border-radius: .4rem; background: #f1f5f9; }
    dl { display: grid; grid-template-columns: minmax(90px, 1fr) minmax(0, 3fr); gap: .5rem; margin-block: .5rem; }
    dt { font-weight: 600; }
    dd, pre { white-space: pre-wrap; overflow-wrap: anywhere; }
    pre { padding: .6rem; background: #f1f5f9; }
</style>
