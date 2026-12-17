function syncQuickFilterPills() {
    document.querySelectorAll('.quick-store-pill').forEach(btn => {
        const st = btn.getAttribute('data-quick-store') || '';
        if (st === (dealsState.platform || '')) {
            btn.className = 'quick-store-pill px-2.5 py-1 rounded-lg whitespace-nowrap shrink-0 flex items-center gap-1.5 transition bg-slate-900 text-white shadow-2xs';
        } else {
            btn.className = 'quick-store-pill px-2.5 py-1 rounded-lg whitespace-nowrap shrink-0 flex items-center gap-1.5 transition bg-slate-100 hover:bg-slate-200 text-slate-700';
        }
    });
    const u499 = document.getElementById('quickUnder499Btn');
    if (u499) {
        u499.className = (dealsState.maxPrice === 499 && !dealsState.minPrice)
            ? 'px-2.5 py-1 rounded-lg whitespace-nowrap shrink-0 transition bg-emerald-600 text-white shadow-2xs'
            : 'px-2.5 py-1 rounded-lg whitespace-nowrap shrink-0 transition bg-emerald-50 text-emerald-700 border border-emerald-200 hover:bg-emerald-100';
    }
    const u999 = document.getElementById('quickUnder999Btn');
    if (u999) {
        u999.className = (dealsState.maxPrice === 999 && !dealsState.minPrice)
            ? 'px-2.5 py-1 rounded-lg whitespace-nowrap shrink-0 transition bg-blue-600 text-white shadow-2xs'
            : 'px-2.5 py-1 rounded-lg whitespace-nowrap shrink-0 transition bg-blue-50 text-blue-700 border border-blue-200 hover:bg-blue-100';
    }
    const d60 = document.getElementById('quickDisc60Btn');
    if (d60) {
        d60.className = (dealsState.minDiscount >= 60)
            ? 'px-2.5 py-1 rounded-lg whitespace-nowrap shrink-0 transition bg-rose-600 text-white shadow-2xs'
            : 'px-2.5 py-1 rounded-lg whitespace-nowrap shrink-0 transition bg-rose-50 text-rose-700 border border-rose-200 hover:bg-rose-100';
    }
    renderActiveFilterChips();
}

function renderActiveFilterChips() {
    const bar = document.getElementById('activeFilterChipsBar');
    if (!bar) return;
    const chips = [];
    if (dealsState.search) chips.push({ key: 'search', label: `Search: "${escapeHtmlGlobal(dealsState.search)}"` });
    if (dealsState.platform) chips.push({ key: 'platform', label: `Store: ${dealsState.platform.charAt(0).toUpperCase() + dealsState.platform.slice(1)}` });
    if (dealsState.gender) chips.push({ key: 'gender', label: `For: ${dealsState.gender.charAt(0).toUpperCase() + dealsState.gender.slice(1)}` });
    if (dealsState.minDiscount > 0) chips.push({ key: 'minDiscount', label: `${dealsState.minDiscount}%+ Off` });
    if (dealsState.minPrice > 0 || dealsState.maxPrice > 0) {
        const rangeLbl = (dealsState.minPrice > 0 && dealsState.maxPrice > 0)
            ? `₹${formatInrGlobal(dealsState.minPrice)} – ₹${formatInrGlobal(dealsState.maxPrice)}`
            : (dealsState.maxPrice > 0 ? `Under ₹${formatInrGlobal(dealsState.maxPrice)}` : `Above ₹${formatInrGlobal(dealsState.minPrice)}`);
        chips.push({ key: 'price', label: rangeLbl });
    }
    if (dealsState.minRating > 0) chips.push({ key: 'minRating', label: `${dealsState.minRating}+ ★` });

    if (chips.length === 0) {
        bar.classList.add('hidden');
        bar.classList.remove('flex');
        bar.innerHTML = '';
        return;
    }
    bar.classList.remove('hidden');
    bar.classList.add('flex');
    bar.innerHTML = chips.map(c => `
        <button type="button" onclick="removeSingleFilter('${c.key}')" class="inline-flex items-center gap-1.5 px-2.5 py-1 rounded-full bg-indigo-50 hover:bg-rose-50 text-indigo-700 hover:text-rose-700 border border-indigo-200 hover:border-rose-200 font-bold text-[11px] transition">
            <span>${c.label}</span>
            <span class="font-black">✕</span>
        </button>
    `).join('') + (chips.length > 1 ? `<button type="button" onclick="resetAllFilters()" class="text-[11px] font-bold text-slate-500 hover:text-rose-600 underline ml-1">Clear all</button>` : '');
}

function removeSingleFilter(key) {
    if (key === 'search') {
        dealsState.search = '';
        const si = document.getElementById('globalSearchInput');
        if (si) si.value = '';
    } else if (key === 'platform') { dealsState.platform = ''; }
    else if (key === 'gender') { dealsState.gender = ''; }
    else if (key === 'minDiscount') { dealsState.minDiscount = 0; }
    else if (key === 'price') { dealsState.minPrice = 0; dealsState.maxPrice = 0; }
    else if (key === 'minRating') { dealsState.minRating = 0; }
    dealsState.page = 1;
    pushDealsUrlState();
    syncQuickFilterPills();
    updateActiveFilterBadge();
    loadDeals();
}

function pushDealsUrlState() {
    try {
        const url = new URL(window.location);
        const setOrDel = (k, v) => { if (v) url.searchParams.set(k, v); else url.searchParams.delete(k); };
        setOrDel('search', dealsState.search);
        setOrDel('platform', dealsState.platform);
        setOrDel('gender', dealsState.gender);
        setOrDel('sub', dealsState.sub);
        setOrDel('min_discount', dealsState.minDiscount > 0 ? dealsState.minDiscount : '');
        setOrDel('min_price', dealsState.minPrice > 0 ? dealsState.minPrice : '');
        setOrDel('max_price', dealsState.maxPrice > 0 ? dealsState.maxPrice : '');
        setOrDel('min_rating', dealsState.minRating > 0 ? dealsState.minRating : '');
        url.searchParams.set('page', String(dealsState.page));
        window.history.pushState(dealsState, '', url);
    } catch (e) {}
}

function quickSetStore(plat) {
    dealsState.platform = plat;
    dealsState.page = 1;
    pushDealsUrlState();
    syncQuickFilterPills();
    updateActiveFilterBadge();
    loadDeals();
}

function quickToggleMaxPrice(maxP) {
    if (dealsState.maxPrice === maxP && !dealsState.minPrice) {
        dealsState.maxPrice = 0;
    } else {
        dealsState.minPrice = 0;
        dealsState.maxPrice = maxP;
    }
    dealsState.page = 1;
    pushDealsUrlState();
    syncQuickFilterPills();
    updateActiveFilterBadge();
    loadDeals();
}

function quickToggleMinDiscount(minD) {
    dealsState.minDiscount = (dealsState.minDiscount >= minD) ? 0 : minD;
    dealsState.page = 1;
    pushDealsUrlState();
    syncQuickFilterPills();
    updateActiveFilterBadge();
    loadDeals();
}

function setDealsViewMode(mode) {
    dealsState.viewMode = mode;
    const grid = document.getElementById('dealsGrid');
    const gBtn = document.getElementById('viewModeGridBtn');
    const lBtn = document.getElementById('viewModeListBtn');
    if (mode === 'list') {
        if (grid) grid.className = 'flex flex-col gap-2.5 transition-opacity duration-200';
        if (gBtn) gBtn.className = 'px-2 py-1 rounded-lg text-xs font-bold text-slate-500 hover:text-slate-900 transition flex items-center gap-1';
        if (lBtn) lBtn.className = 'px-2 py-1 rounded-lg text-xs font-bold bg-white text-indigo-600 shadow-2xs transition flex items-center gap-1';
    } else {
        if (grid) grid.className = 'grid grid-cols-2 sm:grid-cols-2 md:grid-cols-3 lg:grid-cols-4 gap-2.5 sm:gap-4 transition-opacity duration-200';
        if (gBtn) gBtn.className = 'px-2 py-1 rounded-lg text-xs font-bold bg-white text-indigo-600 shadow-2xs transition flex items-center gap-1';
        if (lBtn) lBtn.className = 'px-2 py-1 rounded-lg text-xs font-bold text-slate-500 hover:text-slate-900 transition flex items-center gap-1';
    }
    renderDealsCards(dealsState.items);
}

function setMinRating(val) {
    draftFilterState.minRating = val;
    document.querySelectorAll('.rating-chip').forEach(c => {
        c.classList.remove('bg-indigo-600', 'text-white', 'shadow-sm');
        c.classList.add('bg-slate-100', 'text-slate-700');
    });
    const chipId = val === 0 ? 'ratingChip0' : (val === 3.5 ? 'ratingChip35' : (val === 4.0 ? 'ratingChip40' : 'ratingChip45'));
    const active = document.getElementById(chipId);
    if (active) {
        active.classList.add('bg-indigo-600', 'text-white', 'shadow-sm');
        active.classList.remove('bg-slate-100', 'text-slate-700');
    }
}

let dealsAutoRefreshTimer = null;
function startDealsAutoRefresh() {
    if (dealsAutoRefreshTimer) clearInterval(dealsAutoRefreshTimer);
    const settings = window.getUserSettings ? window.getUserSettings() : null;
    const intervalSec = (settings && settings.syncInterval !== undefined && settings.syncInterval > 0) ? Math.max(300, settings.syncInterval) : 600;
    if (intervalSec <= 0) return;
    dealsAutoRefreshTimer = setInterval(() => {
        if (dealsState.page === 1 && !document.hidden) {
            loadDeals(true);
        }
    }, intervalSec * 1000);
}

document.addEventListener('DOMContentLoaded', () => {
    const rawDeals = document.getElementById('initial-deals-data');
    let hasInitialData = false;
    if (rawDeals && rawDeals.textContent.trim()) {
        try {
            const parsed = JSON.parse(rawDeals.textContent);
            if (parsed && parsed.deals && parsed.deals.length > 0) {
                dealsState.items = (parsed.deals || []).map(d => ({
                    ...d,
                    id: d.product_id || d.deal_id,
                    current_price: d.deal_price !== undefined ? d.deal_price : (d.current_price || 0),
                    discount_percent: d.discount_pct !== undefined ? d.discount_pct : (d.discount_percent || 0),
                    drop_percent: d.drop_pct !== undefined ? d.drop_pct : (d.drop_percent || 0),
                    affiliate_url: d.affiliate_url || d.product_url
                }));
                dealsState.totalPages = parsed.total_pages || 1;
                dealsState.itemsMap = {};
                dealsState.items.forEach(d => { dealsState.itemsMap[d.id] = d; });
                hasInitialData = true;
            }
        } catch (e) {}
    }

    if (!hasInitialData) {
        showSkeletonCards(6);
        loadDeals();
    } else {
        if (window.lucide) lucide.createIcons();
        if (typeof syncAllWatchlistHearts === 'function') syncAllWatchlistHearts();
    }
    syncQuickFilterPills();
    updateActiveFilterBadge();
    startDealsAutoRefresh();

    // Dynamically bind global search form on deals page to prevent losing active filters
    const searchForm = document.getElementById('globalSearchForm');
    if (searchForm) {
        searchForm.addEventListener('submit', (e) => {
            e.preventDefault();
            const searchInput = document.getElementById('globalSearchInput');
            const val = searchInput ? searchInput.value.trim() : '';
            dealsState.search = val;
            dealsState.page = 1;
            
            try {
                const url = new URL(window.location);
                if (val) url.searchParams.set('search', val);
                else url.searchParams.delete('search');
                url.searchParams.set('page', '1');
                window.history.pushState(dealsState, '', url);
            } catch (err) {}

            const suggestionsDropdown = document.getElementById('searchSuggestionsDropdown');
            if (suggestionsDropdown) suggestionsDropdown.classList.add('hidden');

            syncQuickFilterPills();
            updateActiveFilterBadge();
            loadDeals();
        });
    }

    const clearBtn = document.getElementById('globalSearchClearBtn');
    if (clearBtn) {
        clearBtn.addEventListener('click', () => {
            dealsState.search = '';
            dealsState.page = 1;
            try {
                const url = new URL(window.location);
                url.searchParams.delete('search');
                url.searchParams.set('page', '1');
                window.history.pushState(dealsState, '', url);
            } catch (err) {}
            loadDeals();
        });
    }
});

function showSkeletonCards(count = 8) {
    const grid = document.getElementById('dealsGrid');
    if (!grid) return;
    grid.innerHTML = Array(count).fill(0).map(() => createSkeletonCardHtml('w-full')).join('');
    grid.classList.remove('opacity-50', 'pointer-events-none');
}

let _activeDealsAbort = null;
let _countBgAbort = null;

async function loadDeals(isBackground = false) {
    if (isBackground && document.hidden) return;
    const grid = document.getElementById('dealsGrid');
    if (!isBackground) {
        if (_activeDealsAbort) { try { _activeDealsAbort.abort(); } catch (e) {} }
        if (_countBgAbort) { try { _countBgAbort.abort(); } catch (e) {} }
        if (typeof showPageProgress === 'function') showPageProgress();
        if (grid) {
            if (dealsState.items && dealsState.items.length > 0) {
                grid.classList.add('opacity-50', 'pointer-events-none');
            } else {
                showSkeletonCards(8);
            }
        }
    }

    try {
        const params = new URLSearchParams({
            page: dealsState.page,
            limit: dealsState.limit,
            sort_by: dealsState.sortBy
        });
        if (dealsState.search) {
            params.append('search', dealsState.search);
            params.append('verified_only', 'false');
        } else {
            params.append('verified_only', dealsState.verifiedOnly ? 'true' : 'false');
        }
        if (dealsState.platform) params.append('platform', dealsState.platform);
        if (dealsState.category) params.append('category', dealsState.category);
        if (dealsState.sub) params.append('sub', dealsState.sub);
        if (dealsState.gender) params.append('gender', dealsState.gender);
        if (dealsState.minDiscount > 0) params.append('min_discount', dealsState.minDiscount);
        if (dealsState.minPrice > 0) params.append('min_price', dealsState.minPrice);
        if (dealsState.maxPrice > 0) params.append('max_price', dealsState.maxPrice);
        if (dealsState.minRating > 0) params.append('min_rating', dealsState.minRating);

        // Stage 1: render cards immediately without blocking on full COUNT(*) table scans
        const fastParams = new URLSearchParams(params);
        if (!isBackground) fastParams.set('include_count', 'false');

        const controller = new AbortController();
        if (!isBackground) _activeDealsAbort = controller;
        const fetchTimeout = setTimeout(() => controller.abort(), 15000);
        let res;
        try {
            res = await fetch(`/api/public/deals?${fastParams.toString()}`, { signal: controller.signal });
        } finally {
            clearTimeout(fetchTimeout);
        }
        if (!res.ok) throw new Error(`Server error: ${res.status}`);
        const data = await res.json();

        dealsState.items = (data.deals || data.items || []).map(d => ({
            ...d,
            id: d.product_id || d.deal_id,
            current_price: d.deal_price !== undefined ? d.deal_price : (d.current_price || 0),
            discount_percent: d.discount_pct !== undefined ? d.discount_pct : (d.discount_percent || 0),
            drop_percent: d.drop_pct !== undefined ? d.drop_pct : (d.drop_percent || 0),
            affiliate_url: d.affiliate_url || d.product_url
        }));
        dealsState.totalPages = data.total_pages || 1;

        const rawMatches = data.total_matches !== undefined ? data.total_matches : (data.total || dealsState.items.length);
        const isDeferredCount = !isBackground && (dealsState.items.length >= dealsState.limit) && (rawMatches === (dealsState.page * dealsState.limit + 1));
        const countEl = document.getElementById('dealsMatchesCount');
        if (countEl) countEl.innerText = isDeferredCount ? `${dealsState.items.length}+` : rawMatches.toLocaleString('en-IN');
        const pageEl = document.getElementById('dealsCurrentPage');
        if (pageEl) pageEl.innerText = data.page || 1;
        const totalPageEl = document.getElementById('dealsTotalPages');
        if (totalPageEl) totalPageEl.innerText = dealsState.totalPages;

        const prevBtn = document.getElementById('dealsPrevBtn');
        if (prevBtn) prevBtn.disabled = (dealsState.page <= 1);
        const nextBtn = document.getElementById('dealsNextBtn');
        if (nextBtn) nextBtn.disabled = (dealsState.page >= dealsState.totalPages);

        renderDealsCards(dealsState.items);
        updateActiveFilterBadge();

        // Stage 2: resolve exact pagination total silently after cards are already visible
        if (isDeferredCount) {
            const bgCtrl = new AbortController();
            _countBgAbort = bgCtrl;
            fetch(`/api/public/deals?${params.toString()}`, { signal: bgCtrl.signal })
                .then(r => r.ok ? r.json() : null)
                .then(fullData => {
                    if (!fullData) return;
                    const exactMatches = fullData.total_matches !== undefined ? fullData.total_matches : (fullData.total || rawMatches);
                    dealsState.totalPages = fullData.total_pages || dealsState.totalPages;
                    if (countEl) countEl.innerText = Number(exactMatches).toLocaleString('en-IN');
                    if (totalPageEl) totalPageEl.innerText = dealsState.totalPages;
                    if (nextBtn) nextBtn.disabled = (dealsState.page >= dealsState.totalPages);
                })
                .catch(() => {});
        }
    } catch (err) {
        if (err && err.name === 'AbortError') return;
        if (grid && (!dealsState.items || dealsState.items.length === 0)) {
            grid.innerHTML = '<div class="col-span-full py-12 text-center text-xs text-rose-600 font-semibold">Unable to load deals. <button onclick="loadDeals()" class="underline ml-1 text-indigo-600">Retry</button></div>';
        }
    } finally {
        if (typeof hidePageProgress === 'function') hidePageProgress();
        if (grid) {
            grid.classList.remove('opacity-50', 'pointer-events-none');
        }
    }
}

function renderDealsCards(items) {
    const grid = document.getElementById('dealsGrid');
    if (items.length === 0) {
        grid.innerHTML = `
            <div class="col-span-full py-16 text-center text-xs text-slate-500 bg-white rounded-2xl border border-slate-200 p-8">
                <span class="text-3xl mb-2 block">🔍</span>
                <span class="font-bold text-slate-800 text-sm">No deals found matching your selected criteria.</span>
                <p class="text-slate-500 mt-1">Try resetting your filters or selecting another category.</p>
                <button onclick="resetAllFilters()" class="mt-4 px-4 py-2 rounded-xl bg-indigo-600 text-white font-bold text-xs">Reset All Filters</button>
            </div>
        `;
        return;
    }

    dealsState.itemsMap = {};
    const seenPids = new Set();
    const seenLinks = new Set();
    const uniqueItems = [];

    items.forEach(d => {
        const pid = d.product_id || d.id;
        const link = (d.affiliate_url || d.product_url || '').split('?')[0].toLowerCase();
        if (seenPids.has(pid) || (link && seenLinks.has(link))) return;
        seenPids.add(pid);
        if (link) seenLinks.add(link);
        dealsState.itemsMap[d.id] = d;
        uniqueItems.push(d);
    });

    if (dealsState.viewMode === 'list') {
        grid.innerHTML = uniqueItems.map(deal => {
            const store = (deal.platform || 'amazon').toLowerCase();
            const storeCfg = GLOBAL_STORES[store] || GLOBAL_STORES.amazon;
            const pid = deal.product_id || deal.id;
            const cp = Math.round(Number(deal.current_price || deal.deal_price || 0));
            const mrp = Math.round(Number(deal.mrp || 0));
            const hasDisc = mrp > cp;
            const discPct = hasDisc ? Math.round(((mrp - cp) / mrp) * 100) : Math.round(deal.discount_percent || 0);
            const savings = hasDisc ? (mrp - cp) : 0;
            const safeTitle = escapeHtmlGlobal(deal.title);
            const isBranded = deal.affiliate_url && (/fktr\.in|myntr\.it|ajiio\.in|clnk\.in|ekaro\.in|amzn\.to|tag=dealpulse/i.test(deal.affiliate_url));
            const buyUrl = isBranded ? deal.affiliate_url : (pid ? `/api/deal/redirect/${pid}` : (deal.affiliate_url || '#'));
            const detailUrl = pid ? `/deal/${pid}` : buyUrl;
            return `
                <div data-deal-id="${pid}" data-deal-price="${cp}" data-deal-mrp="${mrp}" data-deal-title="${safeTitle}" data-deal-url="${buyUrl}" data-deal-platform="${store}"
                     class="bg-white border border-slate-200/85 hover:border-indigo-400 rounded-2xl p-3 flex items-center justify-between gap-4 shadow-2xs hover:shadow-md transition">
                    <div class="flex items-center gap-3.5 min-w-0 flex-1">
                        <a href="${detailUrl}" class="w-16 h-16 sm:w-20 sm:h-20 rounded-xl bg-slate-50 border border-slate-100 p-1.5 flex items-center justify-center shrink-0">
                            <img src="${deal.image_url || '/static/placeholder.svg'}" alt="${safeTitle}" referrerpolicy="no-referrer" class="w-full h-full object-contain" loading="lazy" onerror="this.onerror=null;this.src='/static/placeholder.svg'"/>
                        </a>
                        <div class="min-w-0 flex-1">
                            <div class="flex items-center gap-1.5 mb-1 flex-wrap">
                                <span class="px-2 py-0.5 rounded-md text-[10px] font-extrabold uppercase ${storeCfg.badge}">${storeCfg.name}</span>
                                ${discPct > 0 ? `<span class="px-2 py-0.5 rounded-md text-[10px] font-extrabold bg-rose-50 text-rose-700 border border-rose-200">${discPct}% OFF</span>` : ''}
                                ${deal.rating > 0 ? `<span class="text-[11px] font-bold text-amber-700">★ ${Number(deal.rating).toFixed(1)}</span>` : ''}
                            </div>
                            <a href="${detailUrl}" class="text-sm font-bold text-slate-900 hover:text-indigo-600 line-clamp-1 block transition" title="${safeTitle}">${safeTitle}</a>
                            <a href="${detailUrl}" class="text-[11px] font-semibold text-indigo-600 hover:underline mt-0.5 inline-block">View Price History Chart ↗</a>
                        </div>
                    </div>
                    <div class="flex items-center gap-3 shrink-0">
                        <div class="text-right">
                            <div class="text-lg font-black text-slate-900 tabular-nums">₹${formatInrGlobal(cp)}</div>
                            ${hasDisc ? `<div class="text-xs text-slate-400 line-through tabular-nums">₹${formatInrGlobal(mrp)}</div>` : ''}
                            ${savings > 0 ? `<div class="text-[10px] font-bold text-emerald-700">Save ₹${formatInrGlobal(savings)}</div>` : ''}
                        </div>
                        <a href="${buyUrl}" target="_blank" rel="noopener noreferrer" class="px-4 py-2.5 rounded-xl bg-slate-900 hover:bg-indigo-600 text-white font-extrabold text-xs whitespace-nowrap transition shadow-sm">
                            Shop on ${storeCfg.name} ↗
                        </a>
                    </div>
                </div>
            `;
        }).join('');
    } else {
        grid.innerHTML = uniqueItems.map(deal => createProductCardHtml(deal, { showCheckPrice: true })).join('');
    }

    if (window.lucide) lucide.createIcons();
    if (typeof syncAllWatchlistHearts === 'function') syncAllWatchlistHearts();
}

function onSubcategoryClick(subKey, btn) {
    dealsState.sub = subKey;
    dealsState.page = 1;
    
    const url = new URL(window.location);
    if (subKey) {
        url.searchParams.set('sub', subKey);
    } else {
        url.searchParams.delete('sub');
    }
    url.searchParams.set('page', '1');
    window.history.pushState(dealsState, '', url);

    loadDeals();
}

function syncDraftFilterUI() {
    // 1. Store buttons
    document.querySelectorAll('.store-filter-btn').forEach(btn => {
        btn.className = 'store-filter-btn px-3 py-2.5 rounded-xl text-xs transition flex items-center gap-2 border bg-slate-50 border-slate-200 text-slate-700 hover:bg-slate-100 font-bold';
    });
    const activeStoreKey = draftFilterState.platform ? `filterStore_${draftFilterState.platform}` : 'filterStore_all';
    const activeStoreBtn = document.getElementById(activeStoreKey);
    if (activeStoreBtn) {
        activeStoreBtn.className = 'store-filter-btn px-3 py-2.5 rounded-xl text-xs transition flex items-center gap-2 border bg-indigo-50 border-indigo-600 text-indigo-700 ring-2 ring-indigo-500/20 font-black shadow-sm';
    }

    // 2. Gender buttons
    document.querySelectorAll('.gender-btn').forEach(b => {
        b.className = 'gender-btn px-3 py-2.5 rounded-xl text-xs font-bold transition text-center bg-slate-100 text-slate-700 hover:bg-slate-200';
    });
    const targetGender = draftFilterState.gender || '';
    const activeGenderBtn = document.querySelector(`.gender-btn[data-gender="${targetGender}"]`);
    if (activeGenderBtn) {
        activeGenderBtn.className = 'gender-btn px-3 py-2.5 rounded-xl text-xs font-bold transition text-center bg-indigo-600 text-white shadow-sm';
    }

    // 3. Discount chips
    document.querySelectorAll('.disc-chip').forEach(c => {
        c.classList.remove('bg-indigo-600', 'text-white', 'shadow-sm');
        c.classList.add('bg-slate-100', 'text-slate-700');
    });
    const discChip = document.getElementById(`discChip${draftFilterState.minDiscount || 0}`);
    if (discChip) {
        discChip.classList.remove('bg-slate-100', 'text-slate-700');
        discChip.classList.add('bg-indigo-600', 'text-white', 'shadow-sm');
    }

    // 4. Rating chips
    document.querySelectorAll('.rating-chip').forEach(c => {
        c.classList.remove('bg-indigo-600', 'text-white', 'shadow-sm');
        c.classList.add('bg-slate-100', 'text-slate-700');
    });
    const rVal = draftFilterState.minRating || 0;
    const rKey = rVal === 0 ? 'ratingChip0' : (rVal === 3.5 ? 'ratingChip35' : (rVal === 4.0 ? 'ratingChip40' : 'ratingChip45'));
    const rChip = document.getElementById(rKey);
    if (rChip) {
        rChip.classList.remove('bg-slate-100', 'text-slate-700');
        rChip.classList.add('bg-indigo-600', 'text-white', 'shadow-sm');
    }

    // 5. Price inputs
    const minIn = document.getElementById('minPriceInput');
    if (minIn) minIn.value = draftFilterState.minPrice > 0 ? draftFilterState.minPrice : '';
    const maxIn = document.getElementById('maxPriceInput');
    if (maxIn) maxIn.value = draftFilterState.maxPrice > 0 ? draftFilterState.maxPrice : '';
}

function toggleFilterModal() {
    const modal = document.getElementById('filterProductsModal');
    if (!modal) return;
    const isOpening = modal.classList.contains('hidden');
    if (isOpening) {
        draftFilterState = {
            platform: dealsState.platform || '',
            gender: dealsState.gender || '',
            minDiscount: dealsState.minDiscount || 0,
            minRating: dealsState.minRating || 0,
            minPrice: dealsState.minPrice || 0,
            maxPrice: dealsState.maxPrice || 0
        };
        syncDraftFilterUI();
        modal.classList.remove('hidden');
    } else {
        modal.classList.add('hidden');
    }
}

function closeFilterModal() {
    const modal = document.getElementById('filterProductsModal');
    if (modal) modal.classList.add('hidden');
}

function onStoreFilterChange(plat) {
    draftFilterState.platform = plat;
    syncDraftFilterUI();
}

function onGenderFilterChange(gender) {
    draftFilterState.gender = gender;
    syncDraftFilterUI();
}

function setMinDiscount(pct) {
    draftFilterState.minDiscount = pct;
    syncDraftFilterUI();
}

function onPriceQuickFilter(maxP) {
    draftFilterState.minPrice = 0;
    draftFilterState.maxPrice = maxP;
    syncDraftFilterUI();
}

function applyFilterDrawer() {
    const minVal = parseFloat(document.getElementById('minPriceInput').value) || 0;
    const maxVal = parseFloat(document.getElementById('maxPriceInput').value) || 0;
    draftFilterState.minPrice = minVal;
    draftFilterState.maxPrice = maxVal;

    dealsState.platform = draftFilterState.platform;
    dealsState.gender = draftFilterState.gender;
    dealsState.minDiscount = draftFilterState.minDiscount;
    dealsState.minRating = draftFilterState.minRating;
    dealsState.minPrice = draftFilterState.minPrice;
    dealsState.maxPrice = draftFilterState.maxPrice;
    dealsState.page = 1;

    const searchInput = document.getElementById('globalSearchInput');
    if (searchInput && searchInput.value.trim()) {
        dealsState.search = searchInput.value.trim();
    }

    pushDealsUrlState();
    syncQuickFilterPills();
    updateActiveFilterBadge();
    closeFilterModal();
    loadDeals();
}

function onSortChange(sortBy) {
    dealsState.sortBy = sortBy;
    dealsState.page = 1;
    try {
        const url = new URL(window.location);
        url.searchParams.set('sort_by', sortBy);
        url.searchParams.set('page', '1');
        window.history.pushState(dealsState, '', url);
    } catch (e) {}
    loadDeals();
}

function changeDealsPage(delta) {
    dealsState.page = Math.max(1, dealsState.page + delta);
    pushDealsUrlState();
    window.scrollTo({ top: 150, behavior: 'smooth' });
    loadDeals();
}

function resetAllFilters() {
    draftFilterState = {
        platform: '',
        gender: '',
        minDiscount: 0,
        minRating: 0,
        minPrice: 0,
        maxPrice: 0
    };
    syncDraftFilterUI();

    dealsState.page = 1;
    dealsState.platform = '';
    dealsState.sub = '';
    dealsState.gender = '';
    dealsState.minDiscount = 0;
    dealsState.minPrice = 0;
    dealsState.maxPrice = 0;
    dealsState.minRating = 0;
    dealsState.search = '';

    const searchInput = document.getElementById('globalSearchInput');
    if (searchInput) searchInput.value = '';
    const clearBtn = document.getElementById('globalSearchClearBtn');
    if (clearBtn) clearBtn.classList.add('hidden');

    pushDealsUrlState();
    syncQuickFilterPills();
    updateActiveFilterBadge();
    closeFilterModal();
    loadDeals();
}

function updateActiveFilterBadge() {
    let count = 0;
    if (dealsState.gender) count++;
    if (dealsState.platform) count++;
    if (dealsState.minDiscount > 0) count++;
    if (dealsState.minPrice > 0 || dealsState.maxPrice > 0) count++;
    if (dealsState.minRating > 0) count++;
    
    const badge = document.getElementById('activeFilterBadge');
    if (badge) {
        if (count > 0) {
            badge.textContent = count;
            badge.classList.remove('hidden');
        } else {
            badge.classList.add('hidden');
        }
    }
}

window.toggleFilterModal = toggleFilterModal;
window.closeFilterModal = closeFilterModal;
window.applyFilterDrawer = applyFilterDrawer;
window.resetAllFilters = resetAllFilters;

window.addEventListener('popstate', function(e) {
    const params = new URLSearchParams(window.location.search);
    dealsState.category = params.get('category') || (window.__DEALS_INIT_CAT__ || '');
    dealsState.sub = params.get('sub') || '';
    dealsState.gender = params.get('gender') || '';
    dealsState.platform = params.get('platform') || '';
    dealsState.search = params.get('search') || '';
    dealsState.minDiscount = parseFloat(params.get('min_discount') || '0') || 0;
    dealsState.minPrice = parseFloat(params.get('min_price') || '0') || 0;
    dealsState.maxPrice = parseFloat(params.get('max_price') || '0') || 0;
    dealsState.minRating = parseFloat(params.get('min_rating') || '0') || 0;
    dealsState.page = parseInt(params.get('page') || '1', 10);
    syncQuickFilterPills();
    updateActiveFilterBadge();
    loadDeals();
});
