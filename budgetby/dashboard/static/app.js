// Global Store Registry for authentic badges and branding in light theme
const STORES = {
    amazon: { name: 'Amazon', color: '#FF9900', badge: 'bg-amber-50 text-amber-900 border border-amber-300 font-bold' },
    flipkart: { name: 'Flipkart', color: '#2874F0', badge: 'bg-blue-50 text-blue-700 border border-blue-300 font-bold' },
    myntra: { name: 'Myntra', color: '#FF3F6C', badge: 'bg-pink-50 text-pink-700 border border-pink-300 font-bold' },
    ajio: { name: 'Ajio', color: '#D99814', badge: 'bg-yellow-50 text-yellow-800 border border-yellow-300 font-bold' },
    nykaa: { name: 'Nykaa', color: '#FC2779', badge: 'bg-rose-50 text-rose-700 border border-rose-300 font-bold' }
};

// Rupee formatting utility (Lakhs & Crores standard)
function formatINR(val) {
    if (val === null || val === undefined || isNaN(val)) return '₹0';
    const num = Math.round(Number(val));
    return '₹' + num.toLocaleString('en-IN');
}

// Relative time helper
function formatTimeAgo(dateStr) {
    if (!dateStr) return 'Recently';
    try {
        const dt = new Date(dateStr);
        const now = new Date();
        const diffSec = Math.floor((now - dt) / 1000);
        if (diffSec < 60) return 'Just now';
        if (diffSec < 3600) return `${Math.floor(diffSec / 60)}m ago`;
        if (diffSec < 86400) return `${Math.floor(diffSec / 3600)}h ago`;
        return `${Math.floor(diffSec / 86400)}d ago`;
    } catch (e) {
        return 'Recently';
    }
}

// Exact Date and Time Posted helper (e.g. "07 Sep, 02:45 PM")
function formatPostedDateTime(dateStr) {
    if (!dateStr) return 'Recently posted';
    try {
        const dt = new Date(dateStr);
        if (isNaN(dt.getTime())) return 'Recently posted';
        return dt.toLocaleDateString('en-IN', {
            day: '2-digit',
            month: 'short',
            hour: '2-digit',
            minute: '2-digit',
            hour12: true
        });
    } catch (e) {
        return 'Recently posted';
    }
}

// Web Audio Synthesizer Chime
function playDealChime() {
    try {
        const settings = getUserSettings();
        if (!settings.soundEnabled) return;
        const ctx = new (window.AudioContext || window.webkitAudioContext)();
        const osc = ctx.createOscillator();
        const gain = ctx.createGain();
        osc.type = 'sine';
        osc.frequency.setValueAtTime(587.33, ctx.currentTime); // D5
        osc.frequency.exponentialRampToValueAtTime(880.00, ctx.currentTime + 0.15); // A5
        gain.gain.setValueAtTime(0.04, ctx.currentTime);
        gain.gain.exponentialRampToValueAtTime(0.001, ctx.currentTime + 0.3);
        osc.connect(gain);
        gain.connect(ctx.destination);
        osc.start();
        osc.stop(ctx.currentTime + 0.3);
    } catch (e) {}
}

// User Settings Storage
function getUserSettings() {
    try {
        const saved = localStorage.getItem('budgetby_user_settings');
        if (saved) {
            const parsed = JSON.parse(saved);
            if (parsed && typeof parsed.syncInterval === 'number' && parsed.syncInterval < 600 && parsed.syncInterval > 0) {
                parsed.syncInterval = 600;
                saveUserSettings(parsed);
            }
            return parsed;
        }
        return { syncInterval: 600, soundEnabled: true };
    } catch(e) {
        return { syncInterval: 600, soundEnabled: true };
    }
}
function saveUserSettings(settings) {
    try {
        localStorage.setItem('budgetby_user_settings', JSON.stringify(settings));
    } catch(e) {}
}

function updateSyncInterval(val) {
    const settings = getUserSettings();
    settings.syncInterval = parseInt(val, 10);
    saveUserSettings(settings);
    window.dispatchEvent(new CustomEvent('budgetby:syncRateChanged', { detail: settings.syncInterval }));
}

function toggleSoundPref(enabled) {
    const settings = getUserSettings();
    settings.soundEnabled = enabled;
    saveUserSettings(settings);
    if (enabled) playDealChime();
}

// ── Review Modal & Flag-for-Re-Check ─────────────────────────────────
let _activeReviewDeal = null;

function openReviewModal(deal) {
    _activeReviewDeal = deal || null;
    const idEl = document.getElementById('reviewProductId');
    const titleEl = document.getElementById('reviewProductTitle');
    const urlEl = document.getElementById('reviewProductUrl');
    const priceEl = document.getElementById('reviewObservedPrice');
    const feedbackEl = document.getElementById('reviewModalFeedback');
    const submitBtn = document.getElementById('reviewSubmitBtn');
    const submitBtnText = document.getElementById('reviewSubmitBtnText');

    if (idEl) idEl.value = deal?.id || deal?.product_id || '';
    if (titleEl) titleEl.value = deal?.title || '';
    if (urlEl) urlEl.value = deal?.affiliate_url || deal?.product_url || deal?.url || '';
    if (priceEl) priceEl.value = deal?.current_price || '';
    if (feedbackEl) { feedbackEl.className = 'hidden text-xs rounded-xl p-3 font-medium'; feedbackEl.textContent = ''; }
    if (submitBtn) submitBtn.disabled = false;
    if (submitBtnText) submitBtnText.textContent = 'Submit for Re-Check';

    const overlay = document.getElementById('reviewModalOverlay');
    if (overlay) {
        overlay.classList.remove('opacity-0', 'pointer-events-none');
        if (window.lucide) lucide.createIcons();
    }
}

function closeReviewModal() {
    const overlay = document.getElementById('reviewModalOverlay');
    if (overlay) overlay.classList.add('opacity-0', 'pointer-events-none');
    _activeReviewDeal = null;
}

async function submitReviewForm(event) {
    if (event) event.preventDefault();
    const submitBtn = document.getElementById('reviewSubmitBtn');
    const submitBtnText = document.getElementById('reviewSubmitBtnText');
    const feedbackEl = document.getElementById('reviewModalFeedback');

    const productId = document.getElementById('reviewProductId')?.value?.trim();
    const url = document.getElementById('reviewProductUrl')?.value?.trim();
    const title = document.getElementById('reviewProductTitle')?.value?.trim();
    const price = document.getElementById('reviewObservedPrice')?.value?.trim();
    const notes = document.getElementById('reviewNotes')?.value?.trim();

    if (!productId && !url) {
        if (feedbackEl) {
            feedbackEl.className = 'text-xs rounded-xl p-3 font-medium bg-rose-50 text-rose-700 border border-rose-200';
            feedbackEl.textContent = '⚠️ Please enter a product URL to continue.';
        }
        return;
    }

    if (submitBtn) { submitBtn.disabled = true; }
    if (submitBtnText) submitBtnText.textContent = 'Submitting…';

    try {
        const payload = {};
        if (productId) payload.product_id = productId;
        if (url) payload.url = url;
        if (title) payload.title = title;
        if (price) payload.observed_price = parseFloat(price);
        if (notes) payload.notes = notes;

        const res = await fetch('/api/public/submit-review', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            cache: 'no-store',
            body: JSON.stringify(payload)
        });
        const data = await res.json();

        if (res.ok && (data.status === 'success' || data.status === 'already_queued')) {
            if (feedbackEl) {
                feedbackEl.className = 'text-xs rounded-xl p-3 font-medium bg-emerald-50 text-emerald-800 border border-emerald-200';
                feedbackEl.textContent = '✅ Queued for price re-check! Our scrapers will re-check this product in the next scan cycle.';
            }
            if (submitBtnText) submitBtnText.textContent = '✓ Submitted!';
            setTimeout(() => closeReviewModal(), 2200);
        } else {
            throw new Error(data.detail || 'Submission failed');
        }
    } catch (err) {
        if (feedbackEl) {
            feedbackEl.className = 'text-xs rounded-xl p-3 font-medium bg-rose-50 text-rose-700 border border-rose-200';
            feedbackEl.textContent = '⚠️ Could not submit. Please try again or send via Telegram.';
        }
        if (submitBtn) submitBtn.disabled = false;
        if (submitBtnText) submitBtnText.textContent = 'Submit for Re-Check';
    }
}

// Called from deal cards — quick flag without modal
async function handleSendForReview(productId, title, url, currentPrice) {
    let pid = productId, t = title, u = url, cp = currentPrice;
    let btn = null;
    if (productId && typeof productId === 'object' && productId.dataset) {
        btn = productId;
        pid = btn.dataset.pid;
        t = btn.dataset.title;
        u = btn.dataset.url;
        cp = btn.dataset.price;
    } else {
        btn = (window.event?.target)?.closest?.('button') || null;
    }
    const originalHTML = btn ? btn.innerHTML : '';

    if (btn) {
        btn.disabled = true;
        btn.innerHTML = '<svg class="animate-spin w-3 h-3" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5"><path d="M12 2v4M12 18v4M4.93 4.93l2.83 2.83M16.24 16.24l2.83 2.83M2 12h4M18 12h4M4.93 19.07l2.83-2.83M16.24 7.76l2.83-2.83"/></svg><span>Checking…</span>';
    }

    try {
        const payload = { url: u || '', title: t || '', observed_price: cp || 0 };
        if (pid) payload.product_id = String(pid);

        const res = await fetch('/api/public/submit-review', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            cache: 'no-store',
            body: JSON.stringify(payload)
        });
        const data = await res.json();

        if (res.ok && (data.status === 'success' || data.status === 'already_queued')) {
            if (btn) {
                btn.innerHTML = '<svg class="w-3 h-3" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" style="color:#059669"><polyline points="20 6 9 17 4 12"/></svg><span style="color:#047857;font-weight:700">Re-check Queued!</span>';
                setTimeout(() => {
                    btn.disabled = false;
                    btn.innerHTML = originalHTML;
                    if (window.lucide) lucide.createIcons();
                }, 3000);
            }
            showDealNotification('🔍 Price re-check queued! Scrapers will re-check this product shortly.', 'success');
        } else {
            throw new Error('Failed');
        }
    } catch (e) {
        if (btn) { btn.disabled = false; btn.innerHTML = originalHTML; if (window.lucide) lucide.createIcons(); }
        showDealNotification('ℹ️ Please confirm details below to request a price re-check', 'info');
        openReviewModal({ id: pid, title: t, url: u, current_price: cp, affiliate_url: u });
    }
}

function shareDealWhatsApp(title, price, url, platform) {
    const safeTitle = (title || 'Check out this deal').trim();
    const safePrice = price && parseInt(price) > 0 ? `₹${price}` : '';
    const safeStore = platform ? ` on ${platform}` : '';
    const dealLink = url && url.startsWith('http') ? url : (window.location.origin + (url || '/'));
    const message = `🔥 *Found this hot deal${safeStore}!*

🛍️ *${safeTitle}*
💰 *Deal Price: ${safePrice}*

👉 *Grab it here:* ${dealLink}

Tracked via BudgetBy — Free Price Drop Alerts`;
    const waUrl = `https://api.whatsapp.com/send?text=${encodeURIComponent(message)}`;
    window.open(waUrl, '_blank');
}

function copyDealLink(url) {
    const targetUrl = url || window.location.href;
    if (navigator.clipboard && navigator.clipboard.writeText) {
        navigator.clipboard.writeText(targetUrl).then(() => {
            showDealNotification('🔗 Deal link copied to clipboard!', 'success');
        }).catch(() => {
            fallbackCopyText(targetUrl);
        });
    } else {
        fallbackCopyText(targetUrl);
    }
}

function fallbackCopyText(text) {
    try {
        const ta = document.createElement('textarea');
        ta.value = text;
        ta.style.position = 'fixed';
        ta.style.opacity = '0';
        document.body.appendChild(ta);
        ta.select();
        document.execCommand('copy');
        document.body.removeChild(ta);
        showDealNotification('🔗 Deal link copied to clipboard!', 'success');
    } catch (e) {
        prompt('Copy this link:', text);
    }
}

function handleHomeWatchlist(btn, productId) {
    if (!productId) return;
    const card = btn.closest('[data-deal-id]') || btn.closest('.group');
    let title = card?.getAttribute('data-deal-title') || card?.querySelector('a[title]')?.getAttribute('title') || 'Deal';
    let img = card?.querySelector('img')?.getAttribute('src') || '';
    let priceText = card?.getAttribute('data-deal-price') || card?.querySelector('.font-black.text-slate-900')?.textContent?.replace(/[^\d]/g, '') || '0';
    let mrpText = card?.getAttribute('data-deal-mrp') || '0';
    let url = card?.getAttribute('data-deal-url') || `/deal/${productId}`;
    let platform = card?.getAttribute('data-deal-platform') || 'store';
    let product = {
        id: productId,
        title: title,
        current_price: Math.round(Number(priceText)) || 0,
        mrp: Math.round(Number(mrpText)) || 0,
        affiliate_url: url,
        image_url: img,
        platform: platform
    };
    const added = toggleWatchlist(product);
    const icon = btn.querySelector('svg') || btn.querySelector('i');
    if (added) {
        btn.classList.add('text-rose-500');
        if (icon) icon.classList.add('fill-rose-500', 'text-rose-500');
        showDealNotification('❤️ Saved to your Watchlist!', 'success');
    } else {
        btn.classList.remove('text-rose-500');
        if (icon) icon.classList.remove('fill-rose-500', 'text-rose-500');
        showDealNotification('Removed from Watchlist', 'info');
    }
}

// ── Toast Notification ────────────────────────────────────────────────
function showDealNotification(message, type) {
    const existing = document.getElementById('dealToastNotification');
    if (existing) existing.remove();
    const bgClass = type === 'success' ? 'bg-emerald-600' : (type === 'error' ? 'bg-rose-600' : (type === 'info' ? 'bg-indigo-600' : 'bg-slate-800'));
    const toast = document.createElement('div');
    toast.id = 'dealToastNotification';
    toast.className = `fixed bottom-20 lg:bottom-5 left-1/2 -translate-x-1/2 z-[200] ${bgClass} text-white text-xs font-bold px-4 py-3 rounded-2xl shadow-2xl flex items-center gap-2 transition-opacity duration-300 max-w-[90vw] whitespace-nowrap`;
    toast.textContent = message;
    document.body.appendChild(toast);
    const settings = getUserSettings();
    if (settings && settings.soundEnabled) {
        playDealChime();
    }
    setTimeout(() => { toast.style.opacity = '0'; setTimeout(() => toast.remove(), 400); }, 3200);
}

// Watchlist System (localStorage)
function getWatchlist() {
    try {
        const items = localStorage.getItem('budgetby_watchlist');
        return items ? JSON.parse(items) : [];
    } catch (e) {
        return [];
    }
}
function saveWatchlist(items) {
    try {
        localStorage.setItem('budgetby_watchlist', JSON.stringify(items));
        updateWatchlistBadge();
    } catch (e) {}
}
function isInWatchlist(productId) {
    if (!productId) return false;
    const list = getWatchlist();
    return list.some(item => String(item.id) === String(productId));
}
function toggleWatchlist(product) {
    if (!product || !product.id) return false;
    let list = getWatchlist();
    const index = list.findIndex(item => String(item.id) === String(product.id));
    let added = false;
    if (index > -1) {
        list.splice(index, 1);
        added = false;
    } else {
        list.unshift({
            id: product.id,
            title: product.title,
            current_price: product.current_price,
            mrp: product.mrp,
            platform: product.platform,
            image_url: product.image_url,
            affiliate_url: product.affiliate_url || product.product_url,
            posted_at: product.posted_at || product.deal_time || product.last_checked,
            saved_at: new Date().toISOString()
        });
        added = true;
    }
    saveWatchlist(list);
    renderWatchlistItems();
    return added;
}

function updateWatchlistBadge() {
    const list = getWatchlist();
    const badge = document.getElementById('watchlistCountBadge');
    const mobileBadge = document.getElementById('watchlistCountBadgeMobile');
    const headerCount = document.getElementById('watchlistCountHeader');
    if (badge) {
        badge.innerText = list.length;
        badge.classList.toggle('hidden', list.length === 0);
    }
    if (mobileBadge) {
        mobileBadge.innerText = list.length;
        mobileBadge.classList.toggle('hidden', list.length === 0);
    }
    if (headerCount) {
        headerCount.innerText = list.length;
    }
}

function renderWatchlistItems() {
    const container = document.getElementById('watchlistItemsList');
    if (!container) return;
    const list = getWatchlist();
    if (list.length === 0) {
        container.innerHTML = `
            <div class="py-16 text-center text-slate-400">
                <i data-lucide="heart-off" class="w-10 h-10 mx-auto mb-2 text-slate-300"></i>
                <p class="font-bold text-slate-700 text-sm">Your watchlist is empty</p>
                <p class="text-xs text-slate-500 mt-1 max-w-xs mx-auto">Click the heart icon on any deal to save and monitor it here without creating an account.</p>
            </div>
        `;
        if (window.lucide) lucide.createIcons();
        return;
    }

    container.innerHTML = list.map(item => {
        const storeCfg = STORES[item.platform?.toLowerCase()] || STORES.amazon;
        const detailLink = item.id ? `/deal/${item.id}` : (item.affiliate_url || '#');
        const buyLink = item.affiliate_url || (item.id ? `/api/deal/redirect/${item.id}` : '#');
        return `
            <div class="p-3 rounded-xl bg-slate-50 border border-slate-200 flex gap-3 items-center justify-between group">
                <a href="${detailLink}" class="w-14 h-14 rounded-lg bg-white p-1 flex items-center justify-center shrink-0 border border-slate-200 overflow-hidden">
                    <img src="${item.image_url || '/static/placeholder.svg'}" alt="" referrerpolicy="no-referrer" class="w-full h-full object-contain" onerror="this.onerror=null;this.src='/static/placeholder.svg'"/>
                </a>
                <div class="flex-1 min-w-0">
                    <div class="flex items-center gap-1.5 mb-1">
                        <span class="px-1.5 py-0.5 rounded text-[9px] font-bold ${storeCfg.badge}">${storeCfg.name}</span>
                    </div>
                    <a href="${detailLink}" class="text-xs font-bold text-slate-900 hover:text-indigo-600 line-clamp-1 block">
                        ${escapeHtml(item.title)}
                    </a>
                    <div class="flex items-baseline gap-2 mt-1">
                        <span class="text-sm font-black text-slate-900 tabular-nums">${formatINR(item.current_price)}</span>
                        ${item.mrp && item.mrp > item.current_price ? `<span class="text-[11px] text-slate-400 line-through tabular-nums">${formatINR(item.mrp)}</span>` : ''}
                    </div>
                </div>
                <div class="flex flex-col items-end gap-1.5">
                    <button onclick="removeWatchlistItem('${item.id}')" class="text-slate-400 hover:text-rose-600 p-1 transition" title="Remove">
                        <i data-lucide="trash-2" class="w-4 h-4"></i>
                    </button>
                    <a href="${buyLink}" target="_blank" rel="noopener noreferrer" class="px-2.5 py-1 rounded-lg bg-indigo-600 hover:bg-indigo-700 text-white font-bold text-[10px] transition whitespace-nowrap">
                        Buy ↗
                    </a>
                </div>
            </div>
        `;
    }).join('');

    if (window.lucide) lucide.createIcons();
}

function removeWatchlistItem(id) {
    let list = getWatchlist();
    list = list.filter(item => String(item.id) !== String(id));
    saveWatchlist(list);
    renderWatchlistItems();
    window.dispatchEvent(new CustomEvent('budgetby:watchlistUpdated'));
}

function clearWatchlist() {
    if (confirm('Clear all saved deals from your device watchlist?')) {
        saveWatchlist([]);
        renderWatchlistItems();
        window.dispatchEvent(new CustomEvent('budgetby:watchlistUpdated'));
    }
}

function openWatchlistDrawer() {
    renderWatchlistItems();
    const overlay = document.getElementById('watchlistDrawerOverlay');
    const drawer = document.getElementById('watchlistDrawer');
    overlay.classList.remove('opacity-0', 'pointer-events-none');
    drawer.classList.remove('translate-x-full');
}
function closeWatchlistDrawer() {
    const overlay = document.getElementById('watchlistDrawerOverlay');
    const drawer = document.getElementById('watchlistDrawer');
    overlay.classList.add('opacity-0', 'pointer-events-none');
    drawer.classList.add('translate-x-full');
}

// Mobile Categories Drawer Controller
function openMobileCategoryDrawer() {
    const overlay = document.getElementById('mobileCategoryDrawerOverlay');
    const drawer = document.getElementById('mobileCategoryDrawer');
    if (overlay) overlay.classList.remove('opacity-0', 'pointer-events-none');
    if (drawer) drawer.classList.remove('-translate-x-full');
    if (window.lucide) lucide.createIcons();
}
function closeMobileCategoryDrawer() {
    const overlay = document.getElementById('mobileCategoryDrawerOverlay');
    const drawer = document.getElementById('mobileCategoryDrawer');
    if (overlay) overlay.classList.add('opacity-0', 'pointer-events-none');
    if (drawer) drawer.classList.add('-translate-x-full');
}

// WhatsApp & Direct Link Share Modal
let activeShareDeal = null;
function openShareModal(deal) {
    if (!deal) return;
    activeShareDeal = deal;
    const container = document.getElementById('shareModalContent');
    const storeCfg = STORES[deal.platform?.toLowerCase()] || STORES.amazon;
    const isBranded = (u) => u && /fktr\.in|myntr\.it|ajiio\.in|clnk\.in|ekaro\.in|amzn\.to|tag=dealpulse/i.test(u);
    const dealUrl = isBranded(deal.affiliate_url) ? deal.affiliate_url : ((deal.product_id || deal.id) ? `${window.location.origin}/api/deal/redirect/${deal.product_id || deal.id}` : window.location.href);
    
    container.innerHTML = `
        <div class="p-3 rounded-xl bg-slate-50 border border-slate-200 flex gap-3 items-center mb-3">
            <div class="w-12 h-12 rounded-lg bg-white p-1 flex items-center justify-center shrink-0 border border-slate-200">
                <img src="${deal.image_url || '/static/placeholder.svg'}" class="w-full h-full object-contain" onerror="this.src='/static/placeholder.svg'"/>
            </div>
            <div class="min-w-0 flex-1">
                <span class="px-1.5 py-0.2 rounded text-[9px] font-bold ${storeCfg.badge}">${storeCfg.name}</span>
                <div class="font-bold text-slate-900 truncate mt-0.5">${escapeHtml(deal.title)}</div>
                <div class="font-black text-emerald-700 font-mono text-sm">${formatINR(deal.current_price)}</div>
            </div>
        </div>
    `;

    // Setup WhatsApp link
    const waText = encodeURIComponent(`🔥 Check out this deal on BudgetBy:
${deal.title}
💰 Deal Price: ${formatINR(deal.current_price)}
🔗 Link: ${dealUrl}`);
    const waBtn = document.getElementById('shareWhatsAppBtn');
    if (waBtn) waBtn.href = `https://api.whatsapp.com/send?text=${waText}`;

    const overlay = document.getElementById('shareModalOverlay');
    overlay.classList.remove('opacity-0', 'pointer-events-none');
    if (window.lucide) lucide.createIcons();
}

function closeShareModal() {
    const overlay = document.getElementById('shareModalOverlay');
    overlay.classList.add('opacity-0', 'pointer-events-none');
    const copyText = document.getElementById('shareCopyLinkText');
    if (copyText) copyText.innerText = 'Copy Deal Link';
}

function copyShareDealLink() {
    if (!activeShareDeal) return;
    const isBranded = (u) => u && /fktr\.in|myntr\.it|ajiio\.in|clnk\.in|ekaro\.in|amzn\.to|tag=dealpulse/i.test(u);
    const url = isBranded(activeShareDeal.affiliate_url) ? activeShareDeal.affiliate_url : ((activeShareDeal.product_id || activeShareDeal.id) ? `${window.location.origin}/api/deal/redirect/${activeShareDeal.product_id || activeShareDeal.id}` : window.location.href);
    navigator.clipboard.writeText(url).then(() => {
        const copyText = document.getElementById('shareCopyLinkText');
        if (copyText) copyText.innerText = '✓ Link Copied to Clipboard!';
        setTimeout(() => {
            closeShareModal();
        }, 1200);
    }).catch(() => {
        prompt('Copy this link:', url);
    });
}

// Mobile Nav Toggle
function toggleMobileMenu() {
    const drawer = document.getElementById('mobileNavDrawer');
    if (drawer) {
        drawer.classList.toggle('hidden');
    }
}

// Recent Search Helpers
function getRecentSearches() {
    try {
        const raw = localStorage.getItem('budgetby_recent_searches');
        return raw ? JSON.parse(raw) : [];
    } catch (e) { return []; }
}
function saveRecentSearch(q) {
    const clean = (q || '').trim();
    if (clean.length < 2) return;
    try {
        let list = getRecentSearches().filter(x => x.toLowerCase() !== clean.toLowerCase());
        list.unshift(clean);
        localStorage.setItem('budgetby_recent_searches', JSON.stringify(list.slice(0, 6)));
    } catch (e) {}
}
function renderQuickSearchPanel() {
    const dropdown = document.getElementById('searchSuggestionsDropdown');
    const list = document.getElementById('searchSuggestionsList');
    if (!dropdown || !list) return;
    const recents = getRecentSearches();
    const quickTags = [
        { label: 'Under ₹499', url: '/deals?max_price=499' },
        { label: 'Under ₹999', url: '/deals?max_price=999' },
        { label: '70%+ Loot', url: '/deals?min_discount=70' },
        { label: 'Smartwatches', url: '/deals?search=smartwatch' },
        { label: 'TWS Earbuds', url: '/deals?search=earbuds' }
    ];
    let html = '';
    if (recents.length > 0) {
        html += `<div class="p-3 bg-slate-50/70">
            <div class="flex items-center justify-between mb-2">
                <span class="text-[10px] font-extrabold uppercase tracking-wider text-slate-400">Recent Searches</span>
                <button type="button" onclick="localStorage.removeItem('budgetby_recent_searches'); renderQuickSearchPanel();" class="text-[10px] font-bold text-slate-400 hover:text-rose-600">Clear</button>
            </div>
            <div class="flex flex-wrap gap-1.5">
                ${recents.map(r => `<a href="/deals?search=${encodeURIComponent(r)}" class="px-2.5 py-1 rounded-lg bg-white border border-slate-200 hover:border-indigo-400 hover:text-indigo-600 text-[11px] font-semibold text-slate-700 transition">${escapeHtml(r)}</a>`).join('')}
            </div>
        </div>`;
    }
    html += `<div class="p-3">
        <div class="text-[10px] font-extrabold uppercase tracking-wider text-slate-400 mb-2">Trending Filters &amp; Shortcuts</div>
        <div class="flex flex-wrap gap-1.5">
            ${quickTags.map(t => `<a href="${t.url}" class="px-2.5 py-1 rounded-lg bg-indigo-50/70 border border-indigo-200/70 hover:bg-indigo-100 text-[11px] font-bold text-indigo-700 transition">${t.label}</a>`).join('')}
        </div>
    </div>`;
    list.innerHTML = html;
    dropdown.classList.remove('hidden');
}

// Sync saved hearts across all rendered cards
function syncAllWatchlistHearts() {
    const cards = document.querySelectorAll('[data-deal-id]');
    cards.forEach(card => {
        const pid = card.getAttribute('data-deal-id');
        if (!pid) return;
        const saved = isInWatchlist(pid);
        const btn = card.querySelector('[title="Save to Watchlist"]');
        if (!btn) return;
        const icon = btn.querySelector('svg') || btn.querySelector('i');
        if (saved) {
            btn.classList.add('text-rose-500');
            if (icon) icon.classList.add('fill-rose-500', 'text-rose-500');
        } else {
            btn.classList.remove('text-rose-500');
            if (icon) icon.classList.remove('fill-rose-500', 'text-rose-500');
        }
    });
}

// Search Autocomplete & Keyboard Hotkey
let searchDebounceTimer = null;
document.addEventListener('DOMContentLoaded', () => {
    if (window.lucide) lucide.createIcons();
    updateWatchlistBadge();
    syncAllWatchlistHearts();
    window.addEventListener('budgetby:watchlistUpdated', syncAllWatchlistHearts);

    const searchInput = document.getElementById('globalSearchInput');
    const suggestionsDropdown = document.getElementById('searchSuggestionsDropdown');
    const clearBtn = document.getElementById('globalSearchClearBtn');
    if (searchInput && clearBtn && searchInput.value.trim().length > 0) {
        clearBtn.classList.remove('hidden');
    }

    // '/' Hotkey to focus search
    document.addEventListener('keydown', (e) => {
        if (e.key === '/' && document.activeElement !== searchInput && !['INPUT', 'TEXTAREA', 'SELECT'].includes(document.activeElement.tagName)) {
            e.preventDefault();
            searchInput?.focus();
        }
        if (e.key === 'Escape') {
            suggestionsDropdown?.classList.add('hidden');
            closeWatchlistDrawer();
            closeShareModal();
            closeReviewModal();
            closeMobileCategoryDrawer();
        }
    });

    if (searchInput) {
        searchInput.addEventListener('input', (e) => {
            const q = e.target.value.trim();
            if (clearBtn) clearBtn.classList.toggle('hidden', q.length === 0);
            
            if (q.length < 2) {
                if (q.length === 0) renderQuickSearchPanel();
                else suggestionsDropdown?.classList.add('hidden');
                return;
            }

            clearTimeout(searchDebounceTimer);
            searchDebounceTimer = setTimeout(async () => {
                try {
                    const res = await fetch(`/api/public/search-suggestions?q=${encodeURIComponent(q)}`);
                    const data = await res.json();
                    const deals = data.suggestions || data.deals || data.items || [];
                    renderSearchSuggestions(deals, q);
                } catch (err) {}
            }, 200);
        });

        searchInput.addEventListener('focus', () => {
            const q = searchInput.value.trim();
            if (q.length >= 2) {
                suggestionsDropdown?.classList.remove('hidden');
            } else if (q.length === 0) {
                renderQuickSearchPanel();
            }
        });

        searchInput.addEventListener('keydown', (e) => {
            if (e.key === 'Enter') {
                const q = searchInput.value.trim();
                if (q.length > 0) {
                    e.preventDefault();
                    saveRecentSearch(q);
                    suggestionsDropdown?.classList.add('hidden');
                    if (window.location.pathname === '/deals' && typeof loadDeals === 'function') {
                        const searchForm = document.getElementById('globalSearchForm');
                        if (searchForm) {
                            searchForm.dispatchEvent(new Event('submit', { cancelable: true }));
                        }
                    } else {
                        window.location.href = `/deals?search=${encodeURIComponent(q)}`;
                    }
                }
            }
        });
    }

    if (clearBtn) {
        clearBtn.addEventListener('click', () => {
            if (searchInput) {
                searchInput.value = '';
                searchInput.focus();
                clearBtn.classList.add('hidden');
                renderQuickSearchPanel();
            }
        });
    }

    document.addEventListener('click', (e) => {
        if (!document.getElementById('globalSearchContainer')?.contains(e.target)) {
            suggestionsDropdown?.classList.add('hidden');
        }
    });
});

function renderSearchSuggestions(deals, query) {
    const dropdown = document.getElementById('searchSuggestionsDropdown');
    const list = document.getElementById('searchSuggestionsList');
    if (!dropdown || !list) return;

    if (deals.length === 0) {
        list.innerHTML = `
            <div class="p-4 text-center text-slate-500">
                No matches found for "<span class="text-slate-900 font-bold">${escapeHtml(query)}</span>"
            </div>
        `;
    } else {
        list.innerHTML = deals.map(d => {
            const storeCfg = STORES[d.platform?.toLowerCase()] || STORES.amazon;
            const dealId = d.product_id || d.deal_id || d.id;
            const link = dealId ? `/deal/${dealId}` : `/deals?search=${encodeURIComponent(d.title || query)}`;
            return `
                <a href="${link}" class="p-2.5 flex items-center gap-3 hover:bg-slate-50 transition group">
                    <div class="w-10 h-10 rounded-lg bg-white p-1 flex items-center justify-center border border-slate-200 shrink-0">
                        <img src="${d.image_url || '/static/placeholder.svg'}" class="w-full h-full object-contain" onerror="this.src='/static/placeholder.svg'"/>
                    </div>
                    <div class="flex-1 min-w-0">
                        <div class="flex items-center gap-1.5 mb-0.5">
                            <span class="px-1.5 py-0.2 rounded text-[9px] font-bold ${storeCfg.badge}">${storeCfg.name}</span>
                        </div>
                        <div class="font-bold text-slate-900 truncate group-hover:text-indigo-600 transition">${escapeHtml(d.title)}</div>
                    </div>
                    <div class="text-right shrink-0">
                        <div class="font-black text-slate-900 font-mono">${formatINR(d.current_price || d.deal_price)}</div>
                        ${d.discount_pct ? `<span class="text-[10px] text-emerald-700 font-bold font-mono">-${Math.round(d.discount_pct)}%</span>` : ''}
                    </div>
                </a>
            `;
        }).join('');
    }
    dropdown.classList.remove('hidden');
    if (window.lucide) lucide.createIcons();
}

function escapeHtml(str) {
    if (!str) return '';
    return str
        .replace(/&/g, "&amp;")
        .replace(/</g, "&lt;")
        .replace(/>/g, "&gt;")
        .replace(/"/g, "&quot;")
        .replace(/'/g, "&#039;");
}


// ── Smart Floating Category Dropdown Positioning (Escapes overflow-x-auto) ──
(function initCategoryDropdowns() {
    let currentOpenMenu = null;
    let hideTimer = null;

    const groups = document.querySelectorAll('.cat-dropdown-group');
    groups.forEach(group => {
        const trigger = group.querySelector('.cat-trigger');
        const menu = group.querySelector('.cat-dropdown-menu');
        const chevron = trigger ? trigger.querySelector('[data-lucide="chevron-down"]') : null;
        if (!trigger || !menu) return;

        const showMenu = () => {
            if (hideTimer) clearTimeout(hideTimer);
            if (currentOpenMenu && currentOpenMenu !== menu) {
                currentOpenMenu.classList.add('hidden');
                const prevChevron = currentOpenMenu.closest('.cat-dropdown-group')?.querySelector('[data-lucide="chevron-down"]');
                if (prevChevron) prevChevron.style.transform = '';
            }

            const rect = trigger.getBoundingClientRect();
            menu.style.position = 'fixed';
            menu.style.top = (rect.bottom + 2) + 'px';
            
            const menuWidth = 230;
            let left = rect.left;
            if (left + menuWidth > window.innerWidth - 12) {
                left = Math.max(12, window.innerWidth - menuWidth - 12);
            }
            menu.style.left = left + 'px';
            menu.style.zIndex = '99999';
            menu.classList.remove('hidden');
            if (chevron) chevron.style.transform = 'rotate(180deg)';
            currentOpenMenu = menu;
        };

        const scheduleHide = () => {
            hideTimer = setTimeout(() => {
                menu.classList.add('hidden');
                if (chevron) chevron.style.transform = '';
                if (currentOpenMenu === menu) currentOpenMenu = null;
            }, 120);
        };

        trigger.addEventListener('mouseenter', showMenu);
        trigger.addEventListener('mouseleave', scheduleHide);
        menu.addEventListener('mouseenter', () => {
            if (hideTimer) clearTimeout(hideTimer);
        });
        menu.addEventListener('mouseleave', scheduleHide);
    });

    const categoryRow = document.getElementById('categoryAisleRow');
    const leftFade = document.getElementById('catAisleLeftFade');
    const rightFade = document.getElementById('catAisleRightFade');

    function updateAisleControls() {
        if (!categoryRow) return;
        const sl = categoryRow.scrollLeft;
        const maxScroll = categoryRow.scrollWidth - categoryRow.clientWidth;
        if (leftFade) {
            leftFade.classList.toggle('opacity-0', sl <= 10);
            leftFade.classList.toggle('pointer-events-none', sl <= 10);
        }
        if (rightFade) {
            rightFade.classList.toggle('opacity-0', maxScroll <= 10 || sl >= maxScroll - 10);
        }
    }

    window.scrollCategoryAisle = function(delta) {
        if (!categoryRow) return;
        categoryRow.scrollBy({ left: delta, behavior: 'smooth' });
    };

    if (categoryRow) {
        categoryRow.addEventListener('scroll', () => {
            if (currentOpenMenu) {
                currentOpenMenu.classList.add('hidden');
                currentOpenMenu = null;
            }
            updateAisleControls();
        }, { passive: true });
        window.addEventListener('resize', updateAisleControls, { passive: true });
        setTimeout(updateAisleControls, 80);
    }
    window.addEventListener('scroll', () => {
        if (currentOpenMenu) {
            currentOpenMenu.classList.add('hidden');
            currentOpenMenu = null;
        }
    }, { passive: true });
})();

// ── Smooth Progressive Loading & Page Progress Bar Helpers ──
function setPageProgress(pct) {
    const bar = document.getElementById('pageProgressBar');
    if (!bar) return;
    bar.classList.remove('opacity-0');
    bar.style.width = Math.min(100, Math.max(5, pct)) + '%';
    if (pct >= 100) {
        setTimeout(() => {
            bar.classList.add('opacity-0');
            setTimeout(() => { bar.style.width = '0%'; }, 300);
        }, 350);
    }
}
function showPageProgress() { setPageProgress(70); }
function hidePageProgress() { setPageProgress(100); }

// ── Global Store Theme Configurations ──
const GLOBAL_STORES = {
    amazon: { name: 'Amazon', badge: 'bg-amber-50 text-amber-900 border border-amber-200/90' },
    flipkart: { name: 'Flipkart', badge: 'bg-blue-50 text-blue-900 border border-blue-200/90' },
    myntra: { name: 'Myntra', badge: 'bg-pink-50 text-pink-900 border border-pink-200/90' },
    ajio: { name: 'Ajio', badge: 'bg-yellow-50 text-yellow-900 border border-yellow-200/90' },
    nykaa: { name: 'Nykaa', badge: 'bg-rose-50 text-rose-900 border border-rose-200/90' }
};

function formatInrGlobal(num) {
    if (num === null || num === undefined || isNaN(num)) return '0';
    return Math.round(Number(num)).toLocaleString('en-IN');
}

function formatNumGlobal(num) {
    if (num === null || num === undefined || isNaN(num)) return '0';
    return Math.round(Number(num)).toLocaleString('en-IN');
}

function escapeHtmlGlobal(str) {
    if (!str) return '';
    return String(str)
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;')
        .replace(/'/g, '&#39;');
}

function createSkeletonCardHtml(widthClass = 'w-56 sm:w-64') {
    return `
        <div class="${widthClass} shrink-0 skeleton-card p-2.5 sm:p-3.5 flex flex-col justify-between">
            <div>
                <div class="flex items-center justify-between gap-1.5 mb-2.5">
                    <div class="h-4 w-16 rounded-md shimmer-box"></div>
                    <div class="h-4 w-20 rounded-md shimmer-box"></div>
                </div>
                <div class="w-full h-32 sm:h-44 rounded-xl shimmer-box mb-2.5"></div>
                <div class="flex items-center justify-between mb-2">
                    <div class="h-3 w-12 rounded shimmer-box"></div>
                    <div class="h-3 w-14 rounded shimmer-box"></div>
                </div>
                <div class="space-y-1.5 mt-2">
                    <div class="h-3.5 w-full rounded shimmer-box"></div>
                    <div class="h-3.5 w-3/4 rounded shimmer-box"></div>
                </div>
            </div>
            <div class="mt-3.5 pt-2.5 border-t border-slate-100">
                <div class="flex items-baseline justify-between mb-2">
                    <div class="h-5 w-20 rounded shimmer-box"></div>
                    <div class="h-4 w-12 rounded shimmer-box"></div>
                </div>
                <div class="h-9 w-full rounded-xl shimmer-box"></div>
            </div>
        </div>
    `;
}

function createProductCardHtml(deal, options = '') {
    const opts = (typeof options === 'string') ? { widthClass: options } : (options || {});
    const widthClass = opts.widthClass || '';
    const theme = opts.theme || 'default';
    const showCheckPrice = Boolean(opts.showCheckPrice);

    const store = (deal.platform || 'store').toLowerCase();
    const storeCfg = GLOBAL_STORES[store] || { name: (deal.platform || 'Store').toUpperCase(), badge: 'bg-slate-50 text-slate-700 border border-slate-200' };
    const cp = Math.round(Number(deal.current_price || deal.deal_price || deal.posted_price || 0));
    const mrp = Math.round(Number(deal.mrp || deal.posted_mrp || 0));
    const hasDiscount = mrp > cp;
    const discPct = hasDiscount ? Math.round(((mrp - cp) / mrp) * 100) : Math.round(deal.discount_pct || deal.discount_percent || 0);
    const dropPct = Math.round(deal.drop_pct || deal.drop_percent || 0);
    const savings = hasDiscount ? (mrp - cp) : Math.round(Number(deal.savings_amount || 0));
    const pid = deal.product_id || deal.id || 0;
    const isAtl = deal.is_atl || (deal.all_time_low && cp <= (deal.all_time_low * 1.02));
    const inStock = deal.in_stock !== false;
    const safeTitle = escapeHtmlGlobal(deal.title || 'Product Deal');
    const rawAff = deal.affiliate_url || '';
    const isBrandedAff = (u) => u && /fktr\.in|myntr\.it|ajiio\.in|clnk\.in|ekaro\.in|amzn\.to|tag=dealpulse/i.test(u);
    const buyUrl = isBrandedAff(rawAff) ? rawAff : (pid ? `/api/deal/redirect/${pid}` : (rawAff || '#'));
    const dealDetailUrl = pid ? `/deal/${pid}` : buyUrl;
    const rating = Number(deal.rating || 0);
    const reviews = Number(deal.review_count || 0);
    const badge = deal.badge || '';
    const inWatch = isInWatchlist(pid);

    let topBadgeHtml = '';
    if (theme === 'drops' && dropPct > 0) {
        topBadgeHtml = `<span class="inline-flex items-center gap-1 px-2 py-0.5 rounded-md text-[9px] sm:text-[10px] font-extrabold bg-rose-50 text-rose-700 border border-rose-200/90 whitespace-nowrap"><span>⚡</span> Price Drop</span>`;
    } else if (theme === 'atl' || isAtl) {
        topBadgeHtml = `<span class="inline-flex items-center gap-1 px-2 py-0.5 rounded-md text-[9px] sm:text-[10px] font-extrabold bg-amber-50 text-amber-900 border border-amber-200/90 whitespace-nowrap"><span>👑</span> Lowest Ever</span>`;
    } else if (discPct >= 60) {
        topBadgeHtml = `<span class="inline-flex items-center gap-1 px-2 py-0.5 rounded-md text-[9px] sm:text-[10px] font-extrabold bg-rose-50 text-rose-700 border border-rose-200/90 whitespace-nowrap"><span>🔥</span> Hot Deal</span>`;
    } else if (badge === 'PRICE DROP' || badge === 'PRICE_DROP' || dropPct >= 10) {
        topBadgeHtml = `<span class="inline-flex items-center gap-1 px-2 py-0.5 rounded-md text-[9px] sm:text-[10px] font-bold bg-emerald-50 text-emerald-700 border border-emerald-200/90 whitespace-nowrap"><span>⚡</span> Price Drop</span>`;
    } else {
        topBadgeHtml = `<span class="inline-flex items-center gap-1 px-2 py-0.5 rounded-md text-[9px] sm:text-[10px] font-semibold bg-slate-50 text-slate-600 border border-slate-200 whitespace-nowrap"><span>✓</span> Verified</span>`;
    }

    const borderHover = 'hover:border-emerald-300';
    const ctaBg = 'bg-emerald-600 hover:bg-emerald-700 shadow-sm';

    return `
        <div data-deal-id="${pid}"
             data-deal-price="${cp}"
             data-deal-mrp="${mrp}"
             data-deal-title="${safeTitle}"
             data-deal-url="${buyUrl}"
             data-deal-platform="${store}"
             class="${widthClass} bg-white border border-slate-200/80 ${borderHover} rounded-2xl p-2.5 sm:p-3.5 flex flex-col justify-between transition-all duration-200 shadow-sm hover:shadow-lg hover:-translate-y-1 group relative ${!inStock ? 'opacity-65 grayscale' : ''}">
            ${!inStock ? '<div class="absolute inset-0 bg-white/45 z-20 rounded-2xl pointer-events-none flex items-center justify-center"><span class="bg-slate-900 text-white px-3 py-1 rounded-full font-black tracking-widest text-[10px] uppercase shadow-xl border border-white">Out of Stock</span></div>' : ''}
            <div>
                <div class="flex items-center justify-between gap-1 mb-2 min-w-0">
                    <span class="inline-flex items-center px-2 py-0.5 rounded-md text-[9px] sm:text-[10px] font-extrabold uppercase tracking-wider truncate ${storeCfg.badge}">
                        ${storeCfg.name}
                    </span>
                    ${topBadgeHtml}
                </div>

                <div class="relative w-full h-32 sm:h-44 rounded-xl bg-gradient-to-b from-slate-50/80 to-white p-2 flex items-center justify-center overflow-hidden border border-slate-100">
                    ${discPct > 0 ? `<span class="absolute top-2 left-2 z-10 px-2 py-0.5 rounded-lg text-[10px] sm:text-[11px] font-black bg-rose-600 text-white shadow-sm tabular-nums">${discPct}% OFF</span>` : ''}
                    <a href="${dealDetailUrl}" class="w-full h-full flex items-center justify-center">
                        <img src="${deal.image_url || '/static/placeholder.svg'}"
                             alt="${safeTitle}"
                             referrerpolicy="no-referrer"
                             class="w-full h-full object-contain group-hover:scale-105 transition-transform duration-300"
                             loading="lazy"
                             decoding="async"
                             onload="if(this.naturalWidth<=2 && !this.dataset.fb){this.dataset.fb='1';this.src='/static/placeholder.svg';}"
                             onerror="this.onerror=null;this.src='/static/placeholder.svg'" />
                    </a>

                    <div class="absolute top-2 right-2 flex items-center gap-1 z-10">
                        <button type="button"
                                onclick="event.stopPropagation(); shareDealWhatsApp('${safeTitle.replace(/'/g, "\\'")}', '${cp}', '${buyUrl}', '${storeCfg.name}')"
                                class="p-1.5 rounded-xl bg-white/95 backdrop-blur-md border border-slate-200 text-slate-400 hover:text-emerald-600 hover:border-emerald-200 hover:scale-110 active:scale-95 transition shadow-xs"
                                title="Share on WhatsApp">
                            <svg class="w-3.5 h-3.5" viewBox="0 0 24 24" fill="currentColor"><use href="#ic-wa"/></svg>
                        </button>
                        <button type="button"
                                onclick="event.stopPropagation(); handleHomeWatchlist(this, ${pid})"
                                class="p-1.5 rounded-xl bg-white/95 backdrop-blur-md border border-slate-200 ${inWatch ? 'text-rose-500' : 'text-slate-400'} hover:text-rose-500 hover:border-rose-200 hover:scale-110 active:scale-95 transition shadow-xs"
                                title="Save to Watchlist">
                            <svg class="w-3.5 h-3.5 ${inWatch ? 'fill-rose-500 text-rose-500' : ''}" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M19 14c1.49-1.46 3-3.21 3-5.5A5.5 5.5 0 0 0 16.5 3c-1.76 0-3 .5-4.5 2-1.5-1.5-2.74-2-4.5-2A5.5 5.5 0 0 0 2 8.5c0 2.3 1.5 4.05 3 5.5l7 7Z"/></svg>
                        </button>
                    </div>
                </div>

                <div class="mt-2 flex items-center justify-between gap-1 text-[10px] sm:text-[11px] text-slate-500">
                    ${rating > 0 ? `
                        <span class="inline-flex items-center gap-1 font-bold text-amber-800 bg-amber-50 px-1.5 py-0.5 rounded border border-amber-200/70">
                            <span class="text-amber-500">★</span> ${rating.toFixed(1)}${reviews > 0 ? ` <span class="text-slate-400 font-medium">(${formatNumGlobal(reviews)})</span>` : ''}
                        </span>
                    ` : `
                        <span class="text-slate-400 text-[10px] font-medium flex items-center gap-1">
                            <span class="w-1.5 h-1.5 rounded-full bg-emerald-500"></span> Live Deal
                        </span>
                    `}
                </div>

                <div class="mt-1.5 min-h-[2.25rem] sm:min-h-[2.5rem]">
                    <a href="${dealDetailUrl}"
                       class="text-xs sm:text-sm font-semibold text-slate-900 group-hover:text-emerald-700 line-clamp-2 break-words transition leading-snug tracking-tight"
                       title="${safeTitle}">
                        ${safeTitle}
                    </a>
                </div>
            </div>

            <div class="mt-2.5 sm:mt-3 pt-2 sm:pt-2.5 border-t border-slate-100">
                <div class="flex items-baseline justify-between gap-1.5 mb-2.5 flex-wrap">
                    <div class="flex items-baseline gap-1.5 flex-wrap">
                        <span class="text-base sm:text-xl font-black text-slate-900 tracking-tight tabular-nums">₹${formatInrGlobal(cp)}</span>
                        ${hasDiscount ? `<span class="text-[11px] sm:text-xs text-slate-400 line-through font-medium tabular-nums">₹${formatInrGlobal(mrp)}</span>` : ''}
                    </div>
                    ${savings > 0 ? `<span class="text-[11px] font-extrabold text-emerald-700 tabular-nums shrink-0">Save ₹${formatInrGlobal(savings)}</span>` : ''}
                </div>

                ${buyUrl && buyUrl !== '#' ? `
                <a href="${buyUrl}" target="_blank" rel="noopener noreferrer"
                   class="w-full py-2 sm:py-2.5 px-2.5 sm:px-3 rounded-xl ${ctaBg} active:scale-[0.98] text-white font-extrabold text-[11px] sm:text-sm flex items-center justify-center gap-1.5 transition duration-150 whitespace-nowrap">
                    <span>Shop on ${storeCfg.name}</span>
                    <svg class="w-3.5 h-3.5 shrink-0" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"><path d="M18 13v6a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h6"/><polyline points="15 3 21 3 21 9"/><line x1="10" y1="14" x2="21" y2="3"/></svg>
                </a>` : `
                <div class="w-full py-2 sm:py-2.5 px-3 rounded-xl bg-slate-100 text-slate-400 font-bold text-xs flex items-center justify-center gap-1.5 cursor-not-allowed">
                    <span>Price Tracked</span>
                </div>`}
            </div>
        </div>
    `;
}

// Intent-Debounced Prefetcher + SW Instant Shell Warmup
(function initInstantHoverPrefetch() {
    if ('serviceWorker' in navigator) {
        window.addEventListener('load', () => {
            navigator.serviceWorker.register('/sw.js', { scope: '/' }).catch(() => {});
        }, { once: true });
    }

    const saveData = Boolean(navigator.connection && navigator.connection.saveData);
    const prefetchedUrls = new Set();
    let hoverTimer = null;

    function prefetchLink(href, silentFetch = true) {
        if (saveData || !href || href.startsWith('#') || href.startsWith('javascript:')) return;
        try {
            const url = new URL(href, window.location.origin);
            if (url.origin !== window.location.origin) return;
            if (url.pathname.startsWith('/api/') || url.pathname.startsWith('/pnther/') || url.pathname.startsWith('/admin')) return;
            const norm = url.pathname + url.search;
            if (prefetchedUrls.has(norm) || prefetchedUrls.size >= 24) return;
            prefetchedUrls.add(norm);

            const link = document.createElement('link');
            link.rel = 'prefetch';
            link.href = norm;
            link.as = 'document';
            document.head.appendChild(link);

            if (silentFetch && 'serviceWorker' in navigator && navigator.serviceWorker.controller) {
                fetch(norm, {
                    priority: 'low',
                    credentials: 'same-origin',
                    headers: { 'Accept': 'text/html' }
                }).catch(() => {});
            }
        } catch(e) {}
    }

    if (!saveData) {
        document.addEventListener('mouseover', function(e) {
            const a = e.target.closest('a');
            if (!a || !a.href) return;
            if (hoverTimer) clearTimeout(hoverTimer);
            const href = a.getAttribute('href') || a.href;
            hoverTimer = setTimeout(() => prefetchLink(href), 65);
        }, { passive: true });

        document.addEventListener('mouseout', function() {
            if (hoverTimer) { clearTimeout(hoverTimer); hoverTimer = null; }
        }, { passive: true });

        document.addEventListener('touchstart', function(e) {
            const a = e.target.closest('a');
            if (a && a.href) prefetchLink(a.getAttribute('href') || a.href);
        }, { passive: true });

        // Warm core storefront navigation hubs in SW cache right after page goes idle (0 DB cost on Render)
        window.addEventListener('load', function() {
            try {
                if (sessionStorage.getItem('bb_hubs_warmed_v1')) return;
                const scheduleIdle = window.requestIdleCallback || ((fn) => setTimeout(fn, 700));
                scheduleIdle(() => {
                    try {
                        if (document.visibilityState !== 'visible') return;
                        sessionStorage.setItem('bb_hubs_warmed_v1', '1');
                        const cur = window.location.pathname + window.location.search;
                        ['/', '/deals', '/drops', '/all-time-lows', '/stores'].forEach((hub, idx) => {
                            if (hub !== cur) {
                                setTimeout(() => prefetchLink(hub, true), idx * 140);
                            }
                        });
                    } catch(e) {}
                });
            } catch(e) {}
        }, { once: true });
    }

    // Immediate visual progress bar on internal page navigation (gives instant responsiveness on click)
    document.addEventListener('click', function(e) {
        if (e.defaultPrevented || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey || e.button !== 0) return;
        const a = e.target.closest('a');
        if (!a || a.target === '_blank' || a.hasAttribute('download')) return;
        const rawHref = a.getAttribute('href') || '';
        if (!rawHref || rawHref.startsWith('#') || rawHref.startsWith('javascript:')) return;
        try {
            const url = new URL(rawHref, window.location.origin);
            if (url.origin === window.location.origin && (url.pathname + url.search) !== (window.location.pathname + window.location.search)) {
                if (typeof showPageProgress === 'function') showPageProgress();
            }
        } catch(err) {}
    });

    window.addEventListener('pageshow', function() {
        if (typeof hidePageProgress === 'function') hidePageProgress();
    });
})();
