<script>
    import { onMount } from "svelte";
    import { commerceJob, commerceRecovery } from "$lib/api";

    let data = { listings: [], history: [] };
    let busy = false;
    let status = "";
    let error = "";
    let alive = true;

    onMount(() => {
        void run(load);
        return () => { alive = false; };
    });

    async function load() {
        data = await commerceRecovery();
    }

    async function run(action) {
        busy = true;
        error = "";
        status = "";
        try {
            await action();
        } catch (cause) {
            error = cause.message || "Listing Recovery could not complete the request.";
        } finally {
            busy = false;
        }
    }

    async function refresh() {
        const { jobId } = await commerceRecovery("/refresh", {});
        status = "Refreshing active listings and eBay traffic…";
        const deadline = Date.now() + 5 * 60 * 1000;
        while (alive && Date.now() < deadline) {
            const job = await commerceJob(jobId);
            if (job.status === "failed") throw new Error(job.error || "Refresh failed.");
            if (job.status === "completed") {
                await load();
                status = "Review updated.";
                return;
            }
            await new Promise((resolve) => setTimeout(resolve, 2000));
        }
        if (alive) status = "The worker is still processing this refresh. Reload review to check for updates.";
    }

    async function approve(proposal) {
        await commerceRecovery(`/${proposal.id}/approve`, {});
        await load();
        status = "Approved for manual review in Seller Hub.";
    }

    async function record(event, entry) {
        const fields = Object.fromEntries(new FormData(event.currentTarget));
        await run(async () => {
            await commerceRecovery(`/${entry.id}/outcome`, fields);
            await load();
            status = "Outcome record saved.";
        });
    }

    const costFields = {
        itemCost: "Item cost",
        sellerPaidShipping: "Seller-paid shipping",
        buyerPaidShipping: "Buyer-paid shipping",
        feeRate: "Variable fee rate (e.g. 0.13)",
        fixedFee: "Fixed fees",
        minimumProfit: "Minimum profit",
    };

    async function saveCosts(event, listingId) {
        const fields = Object.fromEntries(new FormData(event.currentTarget));
        await run(async () => {
            await commerceRecovery(`/${encodeURIComponent(listingId)}/costs`, fields);
            await load();
            status = "Cost inputs saved.";
        });
    }

    const money = (value) => value == null || value === ""
        ? "Unavailable" : new Intl.NumberFormat("en-US", { style: "currency", currency: "USD" }).format(value);
    const metric = (value, suffix = "") => value == null ? "Unavailable" : `${value}${suffix}`;
    const delta = (before, after, format = metric) => before == null || after == null
        ? "Pending" : format(after - before);
</script>

<section aria-labelledby="listing-recovery-heading" class="my-4 rounded-lg border border-slate-200 bg-white p-4">
    <div class="flex flex-wrap items-start justify-between gap-3">
        <div>
            <h3 id="listing-recovery-heading" class="text-lg font-bold">Listing Recovery</h3>
            <p class="text-sm text-slate-600">Up to 10 older active listings ranked by the buyer funnel.</p>
            <p class="text-sm text-slate-600">Weekly refresh {data.weekly ? "on" : "off"}</p>
        </div>
        <div class="flex flex-wrap gap-2">
            <button type="button" disabled={busy} on:click={() => run(refresh)}>Refresh &amp; Review</button>
            <button type="button" disabled={busy} on:click={() => run(load)}>Reload review</button>
        </div>
    </div>
    {#if status}<p role="status" class="my-2 text-sm">{status}</p>{/if}
    {#if error}<p role="alert" class="my-2 text-sm text-red-700">{error}</p>{/if}
    {#if !data.listings.length && !busy && !error}
        <p class="my-2 text-sm">Refresh to check for listings eligible for review.</p>
    {/if}
    <ol class="mt-3 divide-y divide-slate-200">
        {#each data.listings as proposal (proposal.id)}
            <li class="py-3">
                <h4 class="font-semibold">
                    <a href={`https://www.ebay.com/itm/${encodeURIComponent(proposal.listingId)}`}
                        target="_blank" rel="noopener noreferrer">{proposal.title}</a>
                </h4>
                <p class="text-sm">{proposal.action} · {proposal.reason}</p>
                <p class="text-sm text-slate-600">
                    Age {metric(proposal.ageDays, " days")} · Impressions {metric(proposal.traffic.impressions)}
                    · Views {metric(proposal.traffic.views)} · CTR {metric(proposal.traffic.ctr, "%")}
                    · Conversion {metric(proposal.traffic.conversion_rate, "%")}
                    {#if proposal.traffic.metric_date} · 30 days through {proposal.traffic.metric_date}{/if}
                </p>
                <details class="my-2 text-sm">
                    <summary class="cursor-pointer">Pricing evidence</summary>
                    <p>Current {money(proposal.currentPrice)} · Profit floor {money(proposal.pricing.floor)}</p>
                    {#if proposal.action === "Lower price"}<p>Proposed price {money(proposal.pricing.candidate)}</p>{/if}
                    <p>{proposal.pricing.source} ? {proposal.pricing.confidence} confidence · {proposal.pricing.comps.length} recent exact matches · {proposal.pricing.olderCount} older matches</p>
                    {#if proposal.pricing.floor == null}<p>Floor requires item cost, fees, and seller-paid shipping.</p>{/if}
                    {#if proposal.pricing.dateRange.length}
                        <p>Matched sales from {proposal.pricing.dateRange[0]} through {proposal.pricing.dateRange[1]}.</p>
                    {/if}
                    {#if proposal.pricing.olderMedian != null}
                        <p>Older sales median including shipping {money(proposal.pricing.olderMedian)}</p>
                    {/if}
                    <p>Median active ask {money(proposal.pricing.activeAsks.medianActivePrice)}</p>
                    {#if proposal.pricing.aiEstimate}<p>AI estimate {money(proposal.pricing.aiEstimate)} · Low confidence</p>{/if}
                    {#if proposal.pricing.trend != null}<p>Median delivered-price change versus prior 90 days {money(proposal.pricing.trend)}</p>{/if}
                    <form class="my-2 flex flex-wrap items-end gap-2" on:submit|preventDefault={(event) => saveCosts(event, proposal.listingId)}>
                        {#each Object.entries(costFields) as [key, label]}
                            <label class="grid">{label}
                                <input name={key} type="number" min="0" step="any" required
                                    value={proposal.pricing.costs[key] ?? ""} />
                            </label>
                        {/each}
                        <button type="submit" disabled={busy}>Save cost inputs</button>
                    </form>
                    <ul>
                        {#each proposal.pricing.comps as comp}
                            <li>{comp.date} · {comp.title || "Matched sale"} · {money(comp.price)} + {money(comp.shipping)} shipping</li>
                        {/each}
                    </ul>
                </details>
                {#if data.history.some((entry) => entry.id === proposal.id)}
                    <span class="text-sm">Approved</span>
                {:else if !["Hold price", "Review available traffic"].includes(proposal.action)}
                    <button type="button" disabled={busy} on:click={() => run(() => approve(proposal))}>
                        Approve proposal
                    </button>
                {/if}
            </li>
        {/each}
    </ol>
    {#if data.history.length}
        <h4 class="mt-4 font-bold">Approved changes and outcomes</h4>
        {#each data.history as entry (entry.id)}
            <details class="my-2 text-sm">
                <summary class="cursor-pointer">{entry.proposal.title} · {entry.proposal.action}</summary>
                <p>30-day change in views {delta(entry.before?.views, entry.after?.views)} · Transactions {delta(entry.before?.transactions, entry.after?.transactions)} · Net profit {delta(entry.profitBefore, entry.profitAfter, money)}</p>
                <p>Traffic windows end {entry.before?.metric_date || "pending"} and {entry.after?.metric_date || "pending"}.</p>
                <form class="mt-2 flex flex-wrap items-end gap-2" on:submit|preventDefault={(event) => record(event, entry)}>
                    <label>Change date <input name="changedOn" type="date" value={entry.changedOn || ""} required /></label>
                    <label>Verified net profit before <input name="profitBefore" type="number" step="0.01" value={entry.profitBefore ?? ""} /></label>
                    <label>Verified net profit after <input name="profitAfter" type="number" step="0.01" value={entry.profitAfter ?? ""} /></label>
                    <button type="submit" disabled={busy}>Save outcome</button>
                </form>
            </details>
        {/each}
    {/if}
</section>
