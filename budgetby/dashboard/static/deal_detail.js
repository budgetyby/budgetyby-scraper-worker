(function() {
    const __c = window.__DEAL_CFG__ || {};
    const hasDenseHistory = Boolean(__c.hasDenseHistory);
    const isBrandNewInit = Boolean(__c.isBrandNewInit);
    const historyData = Array.isArray(__c.historyData) ? __c.historyData : [];
    const currentPrice = Math.round(Number(__c.currentPrice) || 0);
    const atlPrice = Math.round(Number(__c.atlPrice) || 0);
    const mrpVal = Math.round(Number(__c.mrpVal) || 0);
    const pid = __c.pid || 0;
    if (typeof syncAllWatchlistHearts === 'function') {
        syncAllWatchlistHearts();
    } else {
        document.addEventListener('DOMContentLoaded', () => {
            if (typeof syncAllWatchlistHearts === 'function') syncAllWatchlistHearts();
        });
    }

    const skeleton = document.getElementById('historyLoadingSkeleton');
    const chartCard = document.getElementById('historyChartCard');
    const brandNewCard = document.getElementById('historyBrandNewCard');
    const benchmarkCard = document.getElementById('historyBenchmarkCard');
    const container = document.getElementById('chartContainer');
    const svgWrapper = document.getElementById('chartSvgWrapper');
    const tooltip = document.getElementById('chartTooltip');

    let allHistoryPoints = Array.isArray(historyData) ? historyData : [];
    let currentRenderedPoints = null;
    let currentRenderedAtl = atlPrice;
    let activeAtlDate = __c.atlDate || '';
    let activeRangeDays = 'all';
    let activeMrpVal = mrpVal;

    const MONTHS_SHORT = ['Jan','Feb','Mar','Apr','May','Jun','Jul','Aug','Sep','Oct','Nov','Dec'];

    function formatInrClean(val) {
        return Math.round(Number(val) || 0).toLocaleString('en-IN');
    }

    function parseDateParts(raw) {
        if (!raw) return null;
        const str = String(raw).trim();
        const parts = str.split('T')[0].split('-');
        if (parts.length === 3) {
            const y = parseInt(parts[0], 10);
            const m = parseInt(parts[1], 10) - 1;
            const d = parseInt(parts[2], 10);
            if (!isNaN(y) && !isNaN(m) && !isNaN(d)) {
                return { year: y, month: m, day: d };
            }
        }
        const dt = new Date(raw);
        if (!isNaN(dt.getTime())) {
            return { year: dt.getFullYear(), month: dt.getMonth(), day: dt.getDate() };
        }
        return null;
    }

    function parseDateTimestamp(raw) {
        if (!raw) return null;
        const lower = String(raw).trim().toLowerCase();
        if (lower === 'current' || lower === 'now' || lower === 'today') return Date.now();
        const p = parseDateParts(raw);
        if (!p) return null;
        return new Date(p.year, p.month, p.day).getTime();
    }

    function formatDateLabel(rawDate) {
        if (!rawDate) return '';
        const lower = String(rawDate).trim().toLowerCase();
        if (lower === 'current' || lower === 'now') return 'Current';
        if (lower === 'today') return 'Today';
        if (lower === 'previous' || lower === 'initial') return 'Initial';

        const p = parseDateParts(rawDate);
        if (!p) return String(rawDate).slice(0, 10);
        const currentYear = new Date().getFullYear();
        if (p.year !== currentYear) {
            return `${p.day} ${MONTHS_SHORT[p.month]} '${String(p.year).slice(-2)}`;
        }
        return `${p.day} ${MONTHS_SHORT[p.month]}`;
    }

    function formatDateFull(rawDate) {
        if (!rawDate) return '';
        const lower = String(rawDate).trim().toLowerCase();
        if (lower === 'current' || lower === 'now') return 'Current Verified Price (Live)';
        if (lower === 'today') return 'Today (Verified Check)';
        if (lower === 'previous' || lower === 'initial') return 'Previous Verified Check';

        const p = parseDateParts(rawDate);
        if (!p) return String(rawDate);
        return `${p.day} ${MONTHS_SHORT[p.month]} ${p.year}`;
    }

    function formatCalendarDate(rawDate) {
        if (!rawDate) return '';
        const lower = String(rawDate).trim().toLowerCase();
        if (lower === 'current' || lower === 'now' || lower === 'today') {
            const now = new Date();
            return `${now.getDate()} ${MONTHS_SHORT[now.getMonth()]} ${now.getFullYear()}`;
        }
        const p = parseDateParts(rawDate);
        if (!p) return String(rawDate);
        return `${p.day} ${MONTHS_SHORT[p.month]} ${p.year}`;
    }

    function filterPointsByRange(points, rangeKey) {
        if (!Array.isArray(points) || points.length <= 2 || !rangeKey || rangeKey === 'all') {
            return points;
        }
        const days = Number(rangeKey);
        if (!days || days <= 0) return points;

        const timestamps = points.map(p => parseDateTimestamp(p.date));
        const validTs = timestamps.filter(ts => ts !== null);
        if (validTs.length < 2) return points;

        const maxTs = Math.max(...validTs);
        const cutoff = maxTs - days * 86400000;
        const filtered = points.filter((p, idx) => {
            const ts = timestamps[idx];
            return ts === null || ts >= cutoff;
        });

        if (filtered.length < 2) {
            return points.slice(-Math.min(points.length, 2));
        }
        return filtered;
    }

    function formatTimestampAxis(ts, includeYear) {
        const dt = new Date(ts);
        const mon = MONTHS_SHORT[dt.getMonth()];
        const day = dt.getDate();
        if (includeYear) {
            return `${day} ${mon} '${String(dt.getFullYear()).slice(-2)}`;
        }
        return `${day} ${mon}`;
    }

    function computeNiceBounds(minVal, maxVal) {
        let lo = Math.max(0, minVal);
        let hi = maxVal;
        if (hi - lo < 2) {
            const flatPad = Math.max(10, Math.round(lo * 0.10));
            lo = Math.max(0, lo - flatPad);
            hi = hi + flatPad;
        }
        const rawSpan = Math.max(1, hi - lo);
        const paddedMin = Math.max(0, lo - rawSpan * 0.06);
        const paddedMax = hi + rawSpan * 0.08;
        const roughStep = Math.max(1, (paddedMax - paddedMin) / 4);
        const pow10 = Math.pow(10, Math.floor(Math.log10(roughStep)));
        const norm = roughStep / pow10;
        let niceMult = 1;
        if (norm > 8) niceMult = 10;
        else if (norm > 5) niceMult = 8;
        else if (norm > 4) niceMult = 5;
        else if (norm > 2.5) niceMult = 4;
        else if (norm > 2) niceMult = 2.5;
        else if (norm > 1.5) niceMult = 2;
        else if (norm > 1) niceMult = 1.5;

        let step = Math.max(1, Math.round(niceMult * pow10));
        let niceMin = Math.max(0, Math.floor(paddedMin / step) * step);
        let niceMax = Math.ceil(paddedMax / step) * step;
        if (niceMax <= niceMin) niceMax = niceMin + step * 3;
        while ((niceMax - niceMin) / step > 5) {
            step = step * 2;
            niceMin = Math.max(0, Math.floor(paddedMin / step) * step);
            niceMax = Math.ceil(paddedMax / step) * step;
        }

        const ticks = [];
        for (let v = niceMin; v <= niceMax + 0.001; v += step) {
            ticks.push(Math.round(v));
        }
        return { minPrice: niceMin, maxPrice: niceMax, ticks };
    }

    function computeGlobalAtl(points, effectiveAtl) {
        const srcPoints = (Array.isArray(allHistoryPoints) && allHistoryPoints.length > 0) ? allHistoryPoints : points;
        const allPrices = (srcPoints || []).map(p => Math.round(Number(p.price) || currentPrice)).filter(v => v > 0);
        if (currentPrice > 0) allPrices.push(currentPrice);
        if (effectiveAtl > 0) allPrices.push(Math.round(Number(effectiveAtl)));
        return allPrices.length > 0 ? Math.min(...allPrices) : currentPrice;
    }

    function findAtlDateLabel(points, trackedLow, explicitDate) {
        const target = Math.round(Number(trackedLow) || 0);
        if (target <= 0) return explicitDate || '';
        const srcPoints = (Array.isArray(allHistoryPoints) && allHistoryPoints.length > 0) ? allHistoryPoints : (points || []);
        let latestHistRaw = '';
        let sawCurrent = false;
        for (let i = 0; i < srcPoints.length; i++) {
            const pt = srcPoints[i];
            const pVal = Math.round(Number(pt && pt.price) || 0);
            if (pVal <= 0 || pVal > target) continue;
            const rawD = String((pt && pt.date) || '').trim();
            if (!rawD) continue;
            const lower = rawD.toLowerCase();
            if (lower === 'current' || lower === 'now' || lower === 'today') {
                sawCurrent = true;
            } else {
                latestHistRaw = rawD;
            }
        }
        if (latestHistRaw) return formatCalendarDate(latestHistRaw);
        if (explicitDate) return explicitDate;
        if (sawCurrent || (currentPrice > 0 && currentPrice <= target * 1.01)) {
            return formatCalendarDate('today');
        }
        return '';
    }

    function updateHistorySummaryRibbon(points, effectiveAtl, explicitDate) {
        const prices = Array.isArray(points) ? points.map(p => Math.round(Number(p.price) || currentPrice)).filter(v => v > 0) : [];
        const trackedLow = computeGlobalAtl(points, effectiveAtl);
        const displayMrp = activeMrpVal > 0 ? activeMrpVal : (prices.length > 0 ? Math.max(...prices, currentPrice) : currentPrice);
        const atlDateLabel = findAtlDateLabel(points, trackedLow, explicitDate || activeAtlDate);
        if (atlDateLabel) activeAtlDate = atlDateLabel;

        const elCurrent = document.getElementById('histCurrentPrice');
        const elLow = document.getElementById('histLowPrice');
        const elLowDate = document.getElementById('histLowDate');
        const elHeroDate = document.getElementById('heroAtlDate');
        const elMrp = document.getElementById('histMrpPrice');
        const elLegend = document.getElementById('atlChartLegendVal');
        const elLegendDate = document.getElementById('atlChartLegendDate');

        if (elCurrent) elCurrent.textContent = `₹${formatInrClean(currentPrice)}`;
        if (elLow) elLow.textContent = `₹${formatInrClean(trackedLow)}`;
        if (elMrp) elMrp.textContent = `₹${formatInrClean(displayMrp)}`;
        if (elLegend) elLegend.textContent = `₹${formatInrClean(trackedLow)}`;

        const fullPrefixDate = atlDateLabel ? `on ${atlDateLabel}` : '';
        if (elLowDate) {
            elLowDate.textContent = fullPrefixDate;
            elLowDate.classList.toggle('hidden', !fullPrefixDate);
        }
        if (elHeroDate) {
            elHeroDate.textContent = fullPrefixDate;
            elHeroDate.classList.toggle('hidden', !fullPrefixDate);
        }
        if (elLegendDate) {
            elLegendDate.textContent = atlDateLabel ? ` · ${atlDateLabel}` : '';
        }
        document.querySelectorAll('.atl-date-display').forEach(el => {
            el.textContent = fullPrefixDate;
            el.classList.toggle('hidden', !fullPrefixDate);
        });
    }

    window.setChartRange = function(rangeKey) {
        activeRangeDays = rangeKey || 'all';
        document.querySelectorAll('#chartRangeSelector .chart-range-pill').forEach(btn => {
            const isSelected = btn.getAttribute('data-range') === String(activeRangeDays);
            btn.className = isSelected
                ? 'chart-range-pill px-2.5 py-1 rounded-lg text-[11px] font-extrabold bg-indigo-600 text-white shadow-xs transition'
                : 'chart-range-pill px-2.5 py-1 rounded-lg text-[11px] font-bold text-slate-600 hover:text-slate-900 transition';
        });
        const subset = filterPointsByRange(allHistoryPoints, activeRangeDays);
        if (subset && subset.length >= 2) {
            renderSvgChart(subset, currentRenderedAtl);
        }
    };

    function decimatePointsForPlot(points, filledTs, minTs, tsSpan, useTimeScale, plotWidth) {
        const isMobile = plotWidth < 460;
        const bucketPx = isMobile ? 3.5 : 3.0;
        const maxBuckets = Math.max(40, Math.floor(plotWidth / bucketPx));
        if (points.length <= maxBuckets + 8) {
            return { plotPoints: points, plotTs: filledTs };
        }

        const buckets = new Map();
        const total = points.length;
        for (let i = 1; i < total - 1; i++) {
            const frac = useTimeScale
                ? (filledTs[i] - minTs) / Math.max(1, tsSpan)
                : i / Math.max(1, total - 1);
            const b = Math.min(maxBuckets - 1, Math.max(0, Math.floor(frac * maxBuckets)));
            const price = Math.round(Number(points[i].price) || currentPrice);
            let entry = buckets.get(b);
            if (!entry) {
                buckets.set(b, { minIdx: i, maxIdx: i, minP: price, maxP: price });
            } else {
                if (price < entry.minP) { entry.minP = price; entry.minIdx = i; }
                if (price > entry.maxP) { entry.maxP = price; entry.maxIdx = i; }
            }
        }

        const keepSet = new Set([0, total - 1]);
        buckets.forEach(entry => {
            keepSet.add(entry.minIdx);
            keepSet.add(entry.maxIdx);
        });
        const sortedIndices = Array.from(keepSet).sort((a, b) => a - b);
        return {
            plotPoints: sortedIndices.map(idx => points[idx]),
            plotTs: filledTs ? sortedIndices.map(idx => filledTs[idx]) : null,
        };
    }

    function renderSvgChart(points, customAtl) {
        if (!svgWrapper || !container || !Array.isArray(points) || points.length < 2) return;
        currentRenderedPoints = points;
        currentRenderedAtl = (customAtl !== undefined && customAtl !== null) ? Math.round(Number(customAtl)) : atlPrice;

        if (container.clientWidth < 40 || container.clientHeight < 40) {
            requestAnimationFrame(() => renderSvgChart(points, currentRenderedAtl));
            return;
        }

        const effectiveAtl = currentRenderedAtl;
        const rawPrices = points.map(p => Math.round(Number(p.price) || currentPrice));
        updateHistorySummaryRibbon(points, effectiveAtl, activeAtlDate);

        const allVals = [...rawPrices];
        if (effectiveAtl > 0) allVals.push(effectiveAtl);
        if (currentPrice > 0) allVals.push(currentPrice);

        const { minPrice, maxPrice, ticks } = computeNiceBounds(Math.min(...allVals), Math.max(...allVals));
        const priceRange = Math.max(1, maxPrice - minPrice);

        const width = container.clientWidth;
        const height = container.clientHeight;
        const isMobile = width < 520;
        const maxLabelChars = Math.max(...ticks.map(t => `₹${t.toLocaleString('en-IN')}`.length), 4);
        const padLeft = Math.max(isMobile ? 42 : 52, maxLabelChars * (isMobile ? 6.6 : 7.0) + 10);
        const padRight = isMobile ? 12 : 18;
        const padTop = 18;
        const padBottom = 34;

        const plotWidth = Math.max(10, width - padLeft - padRight);
        const plotHeight = Math.max(10, height - padTop - padBottom);

        const rawTs = points.map(p => parseDateTimestamp(p.date));
        const validTs = rawTs.filter(t => t !== null);
        const useTimeScale = validTs.length >= 2 && Math.max(...validTs) > Math.min(...validTs);
        let rawFilledTs = null;
        let minTs = 0;
        let maxTs = 0;
        let tsSpan = 1;

        if (useTimeScale) {
            rawFilledTs = [];
            for (let i = 0; i < rawTs.length; i++) {
                let ts = rawTs[i];
                if (ts === null) {
                    const prevValid = rawFilledTs.length ? rawFilledTs[rawFilledTs.length - 1] : validTs[0];
                    ts = prevValid;
                }
                if (rawFilledTs.length && ts < rawFilledTs[rawFilledTs.length - 1]) {
                    ts = rawFilledTs[rawFilledTs.length - 1];
                }
                rawFilledTs.push(ts);
            }
            minTs = rawFilledTs[0];
            maxTs = rawFilledTs[rawFilledTs.length - 1];
            tsSpan = Math.max(1, maxTs - minTs);
        }

        const { plotPoints, plotTs } = decimatePointsForPlot(points, rawFilledTs, minTs, tsSpan, useTimeScale, plotWidth);
        const cleanPrices = plotPoints.map(p => Math.round(Number(p.price) || currentPrice));
        const ptsX = useTimeScale
            ? plotTs.map(ts => padLeft + ((ts - minTs) / tsSpan) * plotWidth)
            : plotPoints.map((_, idx) => padLeft + (idx / Math.max(1, plotPoints.length - 1)) * plotWidth);

        const getX = (idx) => ptsX[idx];
        const getY = (price) => padTop + plotHeight - ((price - minPrice) / priceRange) * plotHeight;

        // Stepped Price Path (retail prices hold constant between price changes)
        let pathD = `M ${getX(0)} ${getY(cleanPrices[0])}`;
        for (let i = 1; i < plotPoints.length; i++) {
            const xCurr = getX(i);
            const yCurr = getY(cleanPrices[i]);
            pathD += ` H ${xCurr} V ${yCurr}`;
        }

        const areaD = `${pathD} L ${getX(plotPoints.length - 1)} ${padTop + plotHeight} L ${getX(0)} ${padTop + plotHeight} Z`;
        const atlY = effectiveAtl > 0 ? getY(effectiveAtl) : null;

        // Horizontal Y-axis gridlines & crisp readable labels
        const yFontSize = isMobile ? 11 : 11.5;
        let yGridSvg = '';
        ticks.forEach((tickVal, idx) => {
            const yPos = getY(tickVal);
            if (idx > 0) {
                yGridSvg += `<line x1="${padLeft}" y1="${yPos}" x2="${width - padRight}" y2="${yPos}" stroke="#e2e8f0" stroke-width="1" stroke-dasharray="3 3"/>`;
            }
            yGridSvg += `<text x="${padLeft - 8}" y="${yPos + 4}" font-size="${yFontSize}" font-weight="600" fill="#475569" font-family="ui-sans-serif, system-ui, sans-serif" text-anchor="end">₹${tickVal.toLocaleString('en-IN')}</text>`;
        });

        // X-Axis baseline and non-overlapping date ticks (3 mobile, 4 tablet, 5 desktop)
        let xAxisSvg = `<line x1="${padLeft}" y1="${padTop + plotHeight}" x2="${width - padRight}" y2="${padTop + plotHeight}" stroke="#cbd5e1" stroke-width="1.5"/>`;

        const totalPlotPts = plotPoints.length;
        const lastRawLower = String(plotPoints[totalPlotPts - 1].date || '').trim().toLowerCase();
        const xFontSize = isMobile ? 10.5 : 11.5;
        const numTicks = width < 480 ? 3 : (width < 760 ? 4 : 5);
        if (useTimeScale) {
            const spansMultipleYears = new Date(minTs).getFullYear() !== new Date(maxTs).getFullYear();
            for (let k = 0; k < numTicks; k++) {
                const frac = k / Math.max(1, numTicks - 1);
                const x = padLeft + frac * plotWidth;
                const tsTick = minTs + frac * tsSpan;
                const isFirst = (k === 0);
                const isLast = (k === numTicks - 1);
                const anchor = isFirst ? 'start' : (isLast ? 'end' : 'middle');
                const label = (isLast && (lastRawLower === 'current' || lastRawLower === 'now'))
                    ? 'Current'
                    : formatTimestampAxis(tsTick, spansMultipleYears);
                xAxisSvg += `
                    <line x1="${x}" y1="${padTop + plotHeight}" x2="${x}" y2="${padTop + plotHeight + 4}" stroke="#94a3b8" stroke-width="1.5"/>
                    <text x="${x}" y="${padTop + plotHeight + 19}" font-size="${xFontSize}" font-weight="600" fill="#475569" text-anchor="${anchor}">${label}</text>
                `;
            }
        } else {
            const tickIndices = [];
            if (totalPlotPts <= 4) {
                for (let i = 0; i < totalPlotPts; i++) tickIndices.push(i);
            } else {
                for (let k = 0; k < numTicks; k++) {
                    const idx = Math.min(totalPlotPts - 1, Math.round(k * (totalPlotPts - 1) / (numTicks - 1)));
                    if (!tickIndices.includes(idx)) tickIndices.push(idx);
                }
            }

            tickIndices.forEach(idx => {
                const x = getX(idx);
                const isFirst = (idx === 0);
                const isLast = (idx === totalPlotPts - 1);
                const anchor = isFirst ? 'start' : (isLast ? 'end' : 'middle');
                const label = formatDateLabel(plotPoints[idx].date);

                xAxisSvg += `
                    <line x1="${x}" y1="${padTop + plotHeight}" x2="${x}" y2="${padTop + plotHeight + 4}" stroke="#94a3b8" stroke-width="1.5"/>
                    <text x="${x}" y="${padTop + plotHeight + 19}" font-size="${xFontSize}" font-weight="600" fill="#475569" text-anchor="${anchor}">${label}</text>
                `;
            });
        }

        // Clean markers: avoid beaded circle clutter on multi-month histories.
        // Dense charts show ONLY de-duplicated ATL pins + the live endpoint dot.
        const isDenseLine = points.length > 25;
        let lastDotX = -999;
        let lastAtlDotX = -999;
        let staticDotsSvg = '';
        for (let i = 0; i < plotPoints.length; i++) {
            const x = getX(i);
            const y = getY(cleanPrices[i]);
            const isLast = i === plotPoints.length - 1;
            const isLowest = effectiveAtl > 0 && Math.abs(cleanPrices[i] - effectiveAtl) < 1;

            if (isLast) {
                staticDotsSvg += `<circle cx="${x}" cy="${y}" r="8" fill="#4f46e5" fill-opacity="0.16" />`;
                staticDotsSvg += `<circle cx="${x}" cy="${y}" r="4.6" fill="#4f46e5" stroke="#ffffff" stroke-width="2" />`;
                continue;
            }
            if (isLowest) {
                if ((x - lastAtlDotX) >= 32) {
                    lastAtlDotX = x;
                    staticDotsSvg += `<circle cx="${x}" cy="${y}" r="7.5" fill="#f59e0b" fill-opacity="0.20" />`;
                    staticDotsSvg += `<circle cx="${x}" cy="${y}" r="4.5" fill="#f59e0b" stroke="#ffffff" stroke-width="2" />`;
                }
                continue;
            }
            if (!isDenseLine) {
                const isEdge = i === 0;
                const changed = i > 0 && cleanPrices[i] !== cleanPrices[i - 1];
                if ((isEdge || changed) && (x - lastDotX) >= 20) {
                    lastDotX = x;
                    staticDotsSvg += `<circle cx="${x}" cy="${y}" r="3.2" fill="#ffffff" stroke="#4f46e5" stroke-width="1.8" />`;
                }
            }
        }

        // Subtle inline label for the ATL line so users immediately recognize the orange floor
        let atlTagSvg = '';
        if (atlY !== null && atlY >= padTop && atlY <= padTop + plotHeight) {
            const atlText = `ATL ₹${formatInrClean(effectiveAtl)}`;
            const tagW = atlText.length * 6.2 + 12;
            const tagX = padLeft + 6;
            const tagY = (atlY - 22 >= padTop) ? (atlY - 20) : (atlY + 5);
            atlTagSvg = `
                <rect x="${tagX}" y="${tagY}" width="${tagW}" height="16" rx="5" fill="#fffbeb" fill-opacity="0.92" stroke="#fcd34d" stroke-width="1" />
                <text x="${tagX + 6}" y="${tagY + 11.5}" font-size="10" font-weight="700" fill="#92400e" font-family="ui-sans-serif, system-ui, sans-serif">${atlText}</text>
            `;
        }

        const strokeW = isDenseLine ? 1.9 : 2.5;
        const svg = `
        <svg width="100%" height="100%" viewBox="0 0 ${width} ${height}" class="overflow-visible select-none">
            <defs>
                <linearGradient id="chartGradient" x1="0" y1="0" x2="0" y2="1">
                    <stop offset="0%" stop-color="#4f46e5" stop-opacity="0.20"/>
                    <stop offset="100%" stop-color="#4f46e5" stop-opacity="0.0"/>
                </linearGradient>
            </defs>

            <!-- Horizontal Y-Axis Gridlines & Readable Rupee Labels -->
            ${yGridSvg}

            <!-- ATL Reference Line -->
            ${atlY !== null ? `
            <line x1="${padLeft}" y1="${atlY}" x2="${width - padRight}" y2="${atlY}" stroke="#f59e0b" stroke-width="1.5" stroke-dasharray="4 3"/>
            ${atlTagSvg}
            ` : ''}

            <!-- Area & Stepped Price Line -->
            <path d="${areaD}" fill="url(#chartGradient)"/>
            <path d="${pathD}" fill="none" stroke="#4f46e5" stroke-width="${strokeW}" stroke-linecap="round" stroke-linejoin="round"/>

            <!-- X-Axis Line & Date Ticks -->
            ${xAxisSvg}

            <!-- Key Anchor Circles (ATL + Live Current) -->
            <g class="pointer-events-none">
                ${staticDotsSvg}
            </g>

            <!-- Smooth Crosshair Guideline & Hover Highlight (Pointer-events-none) -->
            <g class="pointer-events-none">
                <line id="chartHoverGuide" x1="0" y1="${padTop}" x2="0" y2="${padTop + plotHeight}" stroke="#6366f1" stroke-width="1.5" stroke-dasharray="3 3" opacity="0" />
                <circle id="chartHoverHalo" cx="0" cy="0" r="11" fill="#4f46e5" fill-opacity="0.18" opacity="0" />
                <circle id="chartHoverDot" cx="0" cy="0" r="5.5" fill="#4f46e5" stroke="#ffffff" stroke-width="2.5" opacity="0" />
            </g>

            <!-- Single Full-Plot Interaction Rect (ZERO overlap, ZERO hover flicker) -->
            <rect id="chartPointerOverlay" x="${padLeft}" y="${padTop}" width="${plotWidth}" height="${plotHeight}" fill="transparent" class="cursor-crosshair" style="touch-action: pan-y;" />
        </svg>
        `;

        svgWrapper.innerHTML = svg;

        // Attach single-overlay continuous crosshair tracking using plotted real points
        const activeTooltip = document.getElementById('chartTooltip');
        const guide = svgWrapper.querySelector('#chartHoverGuide');
        const halo = svgWrapper.querySelector('#chartHoverHalo');
        const dot = svgWrapper.querySelector('#chartHoverDot');
        const overlay = svgWrapper.querySelector('#chartPointerOverlay');
        let lastHoveredIdx = -1;

        function renderHoverIndex(idx) {
            if (idx < 0 || idx >= plotPoints.length) return;
            const cx = getX(idx);
            const pNum = cleanPrices[idx];
            const cy = getY(pNum);
            const rawDate = plotPoints[idx].date;
            const pFormatted = pNum.toLocaleString('en-IN');
            const dateFormatted = formatDateFull(rawDate);

            if (guide) {
                guide.setAttribute('x1', cx);
                guide.setAttribute('x2', cx);
                guide.setAttribute('opacity', '1');
            }
            if (halo) {
                halo.setAttribute('cx', cx);
                halo.setAttribute('cy', cy);
                halo.setAttribute('opacity', '1');
            }
            if (dot) {
                dot.setAttribute('cx', cx);
                dot.setAttribute('cy', cy);
                dot.setAttribute('opacity', '1');
            }

            const isPointAtl = (effectiveAtl > 0 && Math.abs(pNum - effectiveAtl) < 1);
            let deltaHtml = '';
            if (idx > 0) {
                const prevP = cleanPrices[idx - 1];
                const diff = pNum - prevP;
                if (diff < 0) {
                    deltaHtml = `<span class="text-[10px] font-bold text-emerald-400">▼ ₹${Math.abs(diff).toLocaleString('en-IN')}</span>`;
                } else if (diff > 0) {
                    deltaHtml = `<span class="text-[10px] font-bold text-rose-400">▲ ₹${diff.toLocaleString('en-IN')}</span>`;
                }
            }

            if (activeTooltip) {
                if (idx !== lastHoveredIdx) {
                    activeTooltip.innerHTML = `
                        <div class="flex items-center gap-2 mb-0.5">
                            <span class="text-sm font-black text-indigo-300 tabular-nums">₹${pFormatted}</span>
                            ${deltaHtml}
                            ${isPointAtl ? '<span class="text-[9px] font-bold px-1.5 py-0.5 rounded bg-amber-400 text-amber-950">★ ATL</span>' : ''}
                        </div>
                        <div class="text-[11px] text-slate-300 flex items-center gap-1.5 whitespace-nowrap">
                            <svg class="w-3 h-3 text-slate-400 shrink-0" fill="none" viewBox="0 0 24 24" stroke="currentColor"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M8 7V3m8 4V3m-9 8h10M5 21h14a2 2 0 002-2V7a2 2 0 00-2-2H5a2 2 0 00-2 2v12a2 2 0 002 2z"/></svg>
                            <span>${dateFormatted}</span>
                        </div>
                    `;
                }

                activeTooltip.classList.remove('hidden');
                const containerWidth = container.clientWidth || width;
                const containerHeight = container.clientHeight || height;
                const cxPx = (cx / width) * containerWidth;
                const cyPx = (cy / height) * containerHeight;
                const tipW = activeTooltip.offsetWidth || 130;
                const tipH = activeTooltip.offsetHeight || 50;

                const clampedLeft = Math.max(6, Math.min(containerWidth - tipW - 6, cxPx - tipW / 2));
                const showBelow = cyPx < (tipH + 18);
                const topPx = showBelow ? Math.min(containerHeight - tipH - 6, cyPx + 14) : Math.max(6, cyPx - tipH - 14);

                activeTooltip.style.left = `${clampedLeft}px`;
                activeTooltip.style.top = `${topPx}px`;
                activeTooltip.style.transform = 'none';
            }

            lastHoveredIdx = idx;
        }

        function handlePointerClientX(clientX) {
            const svgEl = svgWrapper.querySelector('svg');
            if (!svgEl) return;
            const svgRect = svgEl.getBoundingClientRect();
            if (!svgRect.width) return;
            const svgX = ((clientX - svgRect.left) / svgRect.width) * width;
            let idx = 0;
            let bestDist = Infinity;
            for (let i = 0; i < ptsX.length; i++) {
                const dist = Math.abs(ptsX[i] - svgX);
                if (dist <= bestDist) {
                    bestDist = dist;
                    idx = i;
                }
            }
            if (idx !== lastHoveredIdx) {
                renderHoverIndex(idx);
            }
        }

        function hideHover() {
            lastHoveredIdx = -1;
            if (guide) guide.setAttribute('opacity', '0');
            if (halo) halo.setAttribute('opacity', '0');
            if (dot) dot.setAttribute('opacity', '0');
            if (activeTooltip) activeTooltip.classList.add('hidden');
        }

        if (overlay) {
            overlay.addEventListener('pointermove', (e) => handlePointerClientX(e.clientX));
            overlay.addEventListener('pointerdown', (e) => handlePointerClientX(e.clientX));
            overlay.addEventListener('touchstart', (e) => {
                if (e.touches && e.touches[0]) handlePointerClientX(e.touches[0].clientX);
            }, { passive: true });
            overlay.addEventListener('touchmove', (e) => {
                if (e.touches && e.touches[0]) handlePointerClientX(e.touches[0].clientX);
            }, { passive: true });
            overlay.addEventListener('pointerleave', hideHover);
        }
        container._hideHoverFn = hideHover;
    }

    if (container) {
        document.addEventListener('pointerdown', (e) => {
            if (container._hideHoverFn && !container.contains(e.target)) {
                container._hideHoverFn();
            }
        });
    }

    // Debounced window resize handler
    let resizeTimer;
    window.addEventListener('resize', () => {
        clearTimeout(resizeTimer);
        resizeTimer = setTimeout(() => {
            if (currentRenderedPoints && currentRenderedPoints.length >= 2) {
                renderSvgChart(currentRenderedPoints, currentRenderedAtl);
            }
        }, 120);
    });

    // Mobile Sticky Buy Bar visibility (handles both smooth scroll & instant jump scroll)
    const heroBuyCta = document.getElementById('heroBuyCtaBtn');
    const stickyBar = document.getElementById('mobileStickyDealBar');
    if (heroBuyCta && stickyBar) {
        let stickyRaf = false;
        function syncStickyBar() {
            stickyRaf = false;
            const rect = heroBuyCta.getBoundingClientRect();
            if (rect.bottom <= 0) {
                stickyBar.classList.remove('translate-y-full', 'opacity-0', 'pointer-events-none');
            } else {
                stickyBar.classList.add('translate-y-full', 'opacity-0', 'pointer-events-none');
            }
        }
        function scheduleStickySync() {
            if (!stickyRaf) {
                stickyRaf = true;
                requestAnimationFrame(syncStickyBar);
            }
        }
        window.addEventListener('scroll', scheduleStickySync, { passive: true });
        window.addEventListener('resize', scheduleStickySync, { passive: true });
        if ('IntersectionObserver' in window) {
            const obs = new IntersectionObserver(scheduleStickySync, { threshold: [0, 0.1] });
            obs.observe(heroBuyCta);
        }
        syncStickyBar();
    }

    // Load saved local price alert status for this product
    function syncSavedPriceAlertUi() {
        try {
            const alerts = JSON.parse(localStorage.getItem('budgetby_price_alerts') || '{}');
            const entry = alerts[String(pid)];
            const btnText = document.getElementById('heroPriceAlertBtnText');
            const btn = document.getElementById('heroPriceAlertBtn');
            const input = document.getElementById('targetAlertPriceInput');
            if (entry && entry.target && btnText && btn) {
                btnText.textContent = `Alert ≤ ₹${Number(entry.target).toLocaleString('en-IN')}`;
                btn.classList.remove('bg-amber-50', 'text-amber-800', 'border-amber-200');
                btn.classList.add('bg-emerald-50', 'text-emerald-800', 'border-emerald-200');
                if (input) input.value = Math.round(Number(entry.target));
            }
        } catch(e) {}
    }
    syncSavedPriceAlertUi();

    window.openPriceAlertModal = function() {
        const overlay = document.getElementById('priceAlertModalOverlay');
        if (!overlay) return;
        overlay.classList.remove('hidden');
        overlay.classList.add('flex');
        if (window.lucide && typeof window.lucide.createIcons === 'function') {
            window.lucide.createIcons();
        }
        const input = document.getElementById('targetAlertPriceInput');
        if (input) setTimeout(() => input.focus(), 50);
    };

    window.closePriceAlertModal = function() {
        const overlay = document.getElementById('priceAlertModalOverlay');
        if (!overlay) return;
        overlay.classList.add('hidden');
        overlay.classList.remove('flex');
    };

    window.setQuickTargetPrice = function(factorOrAtl) {
        const input = document.getElementById('targetAlertPriceInput');
        if (!input) return;
        let targetVal = currentPrice;
        if (factorOrAtl === 'atl') {
            targetVal = atlPrice > 0 && atlPrice < currentPrice ? atlPrice : Math.max(1, Math.round(currentPrice * 0.85));
        } else {
            targetVal = Math.max(1, Math.round(currentPrice * Number(factorOrAtl)));
        }
        input.value = targetVal;
    };

    window.savePriceAlert = function(e) {
        if (e) e.preventDefault();
        const input = document.getElementById('targetAlertPriceInput');
        const target = Math.max(1, Math.round(Number(input ? input.value : currentPrice * 0.9) || currentPrice));
        try {
            const alerts = JSON.parse(localStorage.getItem('budgetby_price_alerts') || '{}');
            alerts[String(pid)] = {
                pid: pid,
                title: (window._renderedDealsMap[pid] && window._renderedDealsMap[pid].title) || '',
                target: target,
                current: currentPrice,
                updated_at: Date.now()
            };
            localStorage.setItem('budgetby_price_alerts', JSON.stringify(alerts));
        } catch(err) {}
        syncSavedPriceAlertUi();
        closePriceAlertModal();
        if (typeof showToast === 'function') {
            showToast(`Price alert set for ≤ ₹${target.toLocaleString('en-IN')}!`);
        }
    };

    function showKeepaGraph(keepaUrl, nextAtl, explicitAtlDate) {
        const keepaWrap = document.getElementById('keepaChartWrapper');
        const keepaImg = document.getElementById('keepaChartImg');
        const rangeSel = document.getElementById('chartRangeSelector');
        const legendRow = document.getElementById('chartLegendRow');
        if (container) container.classList.add('hidden');
        if (rangeSel) rangeSel.classList.add('hidden');
        if (legendRow) legendRow.classList.add('hidden');
        if (keepaWrap) keepaWrap.classList.remove('hidden');
        if (keepaImg) keepaImg.src = keepaUrl;
        updateHistorySummaryRibbon([], nextAtl, explicitAtlDate);
    }

    function showInteractiveSvgChart(nextAtl, explicitAtlDate) {
        const keepaWrap = document.getElementById('keepaChartWrapper');
        const rangeSel = document.getElementById('chartRangeSelector');
        const legendRow = document.getElementById('chartLegendRow');
        if (keepaWrap) keepaWrap.classList.add('hidden');
        if (container) container.classList.remove('hidden');
        if (rangeSel) rangeSel.classList.remove('hidden');
        if (legendRow) legendRow.classList.remove('hidden');
        if (explicitAtlDate) activeAtlDate = explicitAtlDate;
        renderSvgChart(filterPointsByRange(allHistoryPoints, activeRangeDays), nextAtl);
    }

    // Progressive / Click-to-Reveal Live Price History Retrieval (single fetch, no polling)
    let isHistoryLoading = false;
    window.loadAndRevealPriceHistory = function() {
        if (isHistoryLoading) return;
        isHistoryLoading = true;

        const blurGate = document.getElementById('historyBlurGate');
        const btnReveal = document.getElementById('btnRevealPriceHistory');
        const hintEl = document.getElementById('historyBlurHint');

        if (btnReveal) {
            btnReveal.disabled = true;
            btnReveal.style.pointerEvents = 'none';
            btnReveal.innerHTML = `
                <svg class="animate-spin w-4 h-4 text-white shrink-0" fill="none" viewBox="0 0 24 24">
                    <circle class="opacity-25" cx="12" cy="12" r="10" stroke="currentColor" stroke-width="4"></circle>
                    <path class="opacity-75" fill="currentColor" d="M4 12a8 8 0 018-8v8H4z"></path>
                </svg>
                <span>Retrieving Price History...</span>
            `;
        }
        if (hintEl) {
            hintEl.textContent = 'Querying verified market records...';
        }

        function revealFallback(isBrandNew) {
            if (blurGate) blurGate.classList.add('hidden');
            if (allHistoryPoints && allHistoryPoints.length >= 2) {
                if (chartCard) chartCard.classList.remove('hidden');
                if (brandNewCard) brandNewCard.classList.add('hidden');
                if (benchmarkCard) benchmarkCard.classList.add('hidden');
                renderSvgChart(filterPointsByRange(allHistoryPoints, activeRangeDays), atlPrice);
            } else {
                updateHistorySummaryRibbon([], atlPrice, activeAtlDate);
                if (isBrandNew) {
                    if (brandNewCard) brandNewCard.classList.remove('hidden');
                } else if (benchmarkCard) {
                    benchmarkCard.classList.remove('hidden');
                }
            }
        }

        let hasResolved = false;
        const controller = new AbortController();
        const timer = setTimeout(() => {
            if (hasResolved) return;
            hasResolved = true;
            controller.abort();
            revealFallback(isBrandNewInit);
        }, 12000);

        fetch(`/api/public/deal/${pid}/history-live`, { signal: controller.signal })
            .then(res => res.json())
            .then(data => {
                if (hasResolved) return;
                clearTimeout(timer);
                hasResolved = true;
                if (blurGate) blurGate.classList.add('hidden');

                const hasPoints = Boolean(data && data.points && data.points.length >= 2);
                const hasKeepa = Boolean(data && data.keepa_graph_url);

                if (hasPoints || hasKeepa) {
                    if (data.mrp && Number(data.mrp) > 0) {
                        activeMrpVal = Math.round(Number(data.mrp));
                    }
                    if (hasPoints && data.points.length >= (allHistoryPoints.length || 0)) {
                        allHistoryPoints = data.points;
                    }
                    if (chartCard) chartCard.classList.remove('hidden');
                    if (brandNewCard) brandNewCard.classList.add('hidden');
                    if (benchmarkCard) benchmarkCard.classList.add('hidden');

                    const nextAtl = (data.lowest_price !== undefined && data.lowest_price !== null) ? data.lowest_price : atlPrice;
                    const serverAtlDate = data.atl_date || '';
                    if (serverAtlDate) activeAtlDate = serverAtlDate;
                    const h30 = document.getElementById('heroLow30dVal');
                    const h90 = document.getElementById('heroLow90dVal');
                    const hAtl = document.getElementById('heroAtlVal');
                    if (h30 && data.min_30d) h30.textContent = `₹${formatInrClean(data.min_30d)}`;
                    if (h90 && data.min_90d) h90.textContent = `₹${formatInrClean(data.min_90d)}`;
                    if (hAtl && nextAtl) hAtl.textContent = `₹${formatInrClean(nextAtl)}`;
                    if (nextAtl && currentPrice > 0 && Number(nextAtl) < currentPrice * 0.99) {
                        const heroTopBadge = document.getElementById('heroAtlTopBadge');
                        const heroBullet = document.getElementById('heroAtlBullet');
                        const heroTile = document.getElementById('heroAtlTile');
                        const heroLbl = document.getElementById('heroAtlLabel');
                        if (heroTopBadge) heroTopBadge.classList.add('hidden');
                        if (heroBullet) heroBullet.classList.add('hidden');
                        if (heroTile) {
                            heroTile.classList.remove('border-amber-400', 'bg-amber-50/50');
                            heroTile.classList.add('border-slate-200');
                        }
                        if (heroLbl) {
                            heroLbl.classList.remove('text-amber-800');
                            heroLbl.classList.add('text-slate-400');
                        }
                        if (hAtl) {
                            hAtl.classList.remove('text-amber-900');
                            hAtl.classList.add('text-slate-800');
                        }
                    }

                    if (hasPoints) {
                        showInteractiveSvgChart(nextAtl, serverAtlDate);
                    } else {
                        showKeepaGraph(data.keepa_graph_url, nextAtl, serverAtlDate);
                    }
                } else {
                    if (data && data.atl_date) activeAtlDate = data.atl_date;
                    revealFallback(data && data.is_brand_new !== undefined ? data.is_brand_new : isBrandNewInit);
                }
            })
            .catch(() => {
                if (hasResolved) return;
                clearTimeout(timer);
                hasResolved = true;
                revealFallback(isBrandNewInit);
            });
    };

    function loadProgressiveRelatedDeals() {
        const relGrid = document.getElementById('relatedDealsGrid');
        const relSection = document.getElementById('relatedDealsSection');
        if (!relGrid || !pid) return;
        fetch(`/api/public/deal/${pid}/related`)
            .then(r => r.ok ? r.json() : null)
            .then(data => {
                const items = (data && Array.isArray(data.deals)) ? data.deals : [];
                if (items.length > 0 && typeof createProductCardHtml === 'function') {
                    window._renderedDealsMap = window._renderedDealsMap || {};
                    items.forEach(d => {
                        const dp = d.product_id || d.id;
                        if (dp) window._renderedDealsMap[dp] = d;
                    });
                    relGrid.innerHTML = items.map(deal => createProductCardHtml(deal, { showCheckPrice: true })).join('');
                    if (window.lucide && typeof window.lucide.createIcons === 'function') window.lucide.createIcons();
                    if (typeof syncAllWatchlistHearts === 'function') syncAllWatchlistHearts();
                } else if (relSection) {
                    relSection.classList.add('hidden');
                }
            })
            .catch(() => {
                if (relSection) relSection.classList.add('hidden');
            });
    }

    function initProgressiveInsights() {
        if (hasDenseHistory) {
            const blurGate = document.getElementById('historyBlurGate');
            if (blurGate) blurGate.classList.add('hidden');
            if (chartCard) chartCard.classList.remove('hidden');
            if (allHistoryPoints && allHistoryPoints.length >= 2) {
                showInteractiveSvgChart(atlPrice, activeAtlDate);
            } else if (__c.keepaGraphUrl) {
                showKeepaGraph(__c.keepaGraphUrl, atlPrice, activeAtlDate);
            }
        } else {
            // Non-blocking progressive single fetch so chart & insights reveal right after initial paint
            setTimeout(() => window.loadAndRevealPriceHistory(), 10);
        }

        if (__c.relatedProgressive) {
            loadProgressiveRelatedDeals();
        }
    }

    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', initProgressiveInsights);
    } else {
        initProgressiveInsights();
    }
})();

function triggerNotifyDrop(pid) {
    const btn = document.getElementById('btnNotifyDrop');
    const msg = document.getElementById('notifyMsg');
    if (typeof window.openPriceAlertModal === 'function') {
        window.openPriceAlertModal();
    }
    if (!btn) return;
    btn.disabled = true;
    btn.innerHTML = `<span class="text-white font-bold flex items-center gap-1"><span>✓</span> Price Drop Alert Active</span>`;
    btn.classList.remove('bg-amber-600', 'hover:bg-amber-700');
    btn.classList.add('bg-emerald-600');
    if (msg) {
        msg.textContent = "We'll notify you on Telegram and site notifications when the first price drop occurs!";
        msg.classList.remove('hidden');
    }
}

function triggerLivePriceCheck(pid) {
    const btn = document.getElementById('btnRefreshPrice');
    const msg = document.getElementById('refreshMsg');
    if (!btn) return;
    btn.disabled = true;
    btn.innerHTML = `
        <svg class="animate-spin w-3.5 h-3.5 text-indigo-600 inline-block" fill="none" viewBox="0 0 24 24">
            <circle class="opacity-25" cx="12" cy="12" r="10" stroke="currentColor" stroke-width="4"></circle>
            <path class="opacity-75" fill="currentColor" d="M4 12a8 8 0 018-8v8H4z"></path>
        </svg>
        <span>Checking seller page...</span>
    `;
    fetch(`/api/public/deal/${pid}/refresh`, { method: 'POST' })
        .then(res => res.json())
        .then(data => {
            btn.innerHTML = `<span class="text-emerald-700 font-extrabold flex items-center gap-1"><span>✓</span> Prioritized</span>`;
            if (msg) {
                msg.textContent = 'Price prioritized for immediate live update!';
                msg.classList.remove('hidden');
            }
            setTimeout(() => {
                btn.disabled = false;
                btn.innerHTML = `
                    <svg class="w-3.5 h-3.5 text-slate-500 inline-block" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M21 2v6h-6M3 12a9 9 0 0 1 15-6.7L21 8M3 22v-6h6M21 12a9 9 0 0 1-15 6.7L3 16"/></svg>
                    <span>Check Live Price</span>
                `;
            }, 5000);
        })
        .catch(() => {
            btn.disabled = false;
            btn.innerHTML = `<span>Check Live Price</span>`;
        });
}
