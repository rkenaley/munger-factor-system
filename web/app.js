// ==============================================================================
// MUNGER FACTOR TERMINAL - CLIENT-SIDE REACTIVE CONTROLLER (v2.2)
// ==============================================================================

document.addEventListener('DOMContentLoaded', () => {
    // --------------------------------------------------------------------------
    // 1. GLOBAL STATE
    // --------------------------------------------------------------------------
    const state = {
        currentStep: 1,
        activeFilter: 'all',
        insiderFilterActive: false,
        searchQuery: '',
        sortColumn: 'conviction_m',
        sortAsc: false,
        candidates: [],
        selectedBuys: new Set(),
        lots: [],
        collars: [],
        spreads: [],
        overlay8020Active: true,
        activeOptionsTab: 'spreads',
        radarChart: null,
        isScanning: false,
        status: null,
    };

    // --------------------------------------------------------------------------
    // 2. HTML/URL/CSV ESCAPING & TOAST UTILITIES
    // --------------------------------------------------------------------------
    function escapeHtml(val) {
        return String(val ?? '')
            .replace(/&/g, '&amp;')
            .replace(/</g, '&lt;')
            .replace(/>/g, '&gt;')
            .replace(/"/g, '&quot;')
            .replace(/'/g, '&#39;');
    }

    function safeHref(url) {
        const raw = String(url || '').trim();
        if (raw.startsWith('https://') || raw.startsWith('http://')) {
            return escapeHtml(raw);
        }
        return '#';
    }

    function csvCell(val) {
        let s = String(val ?? '');
        if (/^[=+\-@\t\r]/.test(s)) {
            s = "'" + s;
        }
        return `"${s.replace(/"/g, '""')}"`;
    }

    function showToast(message, icon = "✅", duration = 3500) {
        const toast = document.getElementById('toast-notification');
        const msgEl = document.getElementById('toast-message');
        const iconEl = document.getElementById('toast-icon');
        if (!toast || !msgEl) return;
        msgEl.textContent = message;
        iconEl.textContent = icon;
        toast.classList.add('show');
        setTimeout(() => toast.classList.remove('show'), duration);
    }

    // --------------------------------------------------------------------------
    // 3. WIZARD STEPPER & TAB NAVIGATION
    // --------------------------------------------------------------------------
    function goToStep(stepNumber) {
        stepNumber = parseInt(stepNumber);
        if (stepNumber < 1 || stepNumber > 7) return;
        state.currentStep = stepNumber;

        // Update Stepper UI
        document.querySelectorAll('.wizard-step').forEach(btn => {
            const step = parseInt(btn.getAttribute('data-step'));
            btn.classList.remove('active');
            if (step === stepNumber) {
                btn.classList.add('active');
            } else if (step < stepNumber) {
                btn.classList.add('completed');
            } else {
                btn.classList.remove('completed');
            }
        });

        // Update Panels
        document.querySelectorAll('.stage-panel').forEach(p => p.classList.remove('active'));
        const activePanel = document.getElementById(`stage-${stepNumber}`);
        if (activePanel) activePanel.classList.add('active');

        // Update Quick Jump Tabs
        document.querySelectorAll('.app-tab-btn').forEach(tab => {
            const target = parseInt(tab.getAttribute('data-target-step'));
            if (target === stepNumber) {
                tab.classList.add('active');
            } else {
                tab.classList.remove('active');
            }
        });

        // Smooth scroll to top
        window.scrollTo({ top: 0, behavior: 'smooth' });

        // Trigger context-specific logic
        if (stepNumber === 4 && state.candidates.length === 0) {
            triggerScan();
        } else if (stepNumber === 5) {
            pollWatcherStatus();
            if (state.lots.length === 0) {
                loadFidelityReconciliation();
            }
        } else if (stepNumber === 6) {
            generateOrders();
        } else if (stepNumber === 7) {
            if (state.activeOptionsTab === 'spreads') {
                loadOptionsSpreads();
            } else if (state.activeOptionsTab === 'collars') {
                loadOptionsCollars();
            } else {
                loadOptionsVrp();
            }
        }
    }

    // Stepper click handlers
    document.querySelectorAll('.wizard-step').forEach(btn => {
        btn.addEventListener('click', () => {
            goToStep(btn.getAttribute('data-step'));
        });
    });

    document.querySelectorAll('.btn-nav-step').forEach(btn => {
        btn.addEventListener('click', () => {
            const next = btn.getAttribute('data-next-step');
            if (next) goToStep(next);
        });
    });

    document.querySelectorAll('.app-tab-btn').forEach(btn => {
        btn.addEventListener('click', () => {
            const target = btn.getAttribute('data-target-step');
            if (target) goToStep(target);
        });
    });

    // --------------------------------------------------------------------------
    // 4. SLIDERS & LIVE READOUT BINDINGS
    // --------------------------------------------------------------------------
    const sliders = [
        { id: 'slider-min-munger', badgeId: 'val-min-munger', suffix: 'x', decimals: 1 },
        { id: 'slider-min-sales5y', badgeId: 'val-min-sales5y', suffix: '%', decimals: 1 },
        { id: 'slider-min-roic', badgeId: 'val-min-roic', suffix: '%', decimals: 1 },
        { id: 'slider-max-pe', badgeId: 'val-max-pe', suffix: 'x', decimals: 1 },
        { id: 'slider-max-de', badgeId: 'val-max-de', suffix: 'x', decimals: 1 },
        { id: 'slider-min-insider', badgeId: 'val-min-insider', prefix: '$', decimals: 0, isCurrency: true },
        { id: 'slider-max-alloc', badgeId: 'val-max-alloc', suffix: '%', decimals: 1 },
        { id: 'slider-cash-buffer', badgeId: 'val-cash-buffer', suffix: '%', decimals: 1 },
    ];

    sliders.forEach(s => {
        const input = document.getElementById(s.id);
        const badge = document.getElementById(s.badgeId);
        if (!input || !badge) return;

        input.addEventListener('input', () => {
            let val = parseFloat(input.value);
            if (s.isCurrency) {
                badge.textContent = `$${val.toLocaleString()}`;
            } else {
                badge.textContent = `${val.toFixed(s.decimals)}${s.suffix || ''}`;
            }
        });
    });

    // Checkbox toggles card styling
    ['chk-conjunctive', 'chk-value-trap', 'chk-gating200w', 'chk-cluster-boost', 'chk-csuite-haircut', 'chk-exclude-10b5-1'].forEach(id => {
        const chk = document.getElementById(id);
        const card = document.getElementById(`${id}-card`) || (chk ? chk.closest('.toggle-card') : null);
        if (chk && card) {
            chk.addEventListener('change', () => {
                if (chk.checked) card.classList.add('active');
                else card.classList.remove('active');
            });
        }
    });

    // Universe radio card styling & auto-rescan
    document.querySelectorAll('input[name="universe-choice"]').forEach(radio => {
        radio.addEventListener('change', () => {
            document.querySelectorAll('input[name="universe-choice"]').forEach(r => {
                const card = r.closest('.toggle-card');
                if (card) {
                    if (r.checked) card.classList.add('active');
                    else card.classList.remove('active');
                }
            });
            triggerScan();
        });
    });

    // Strategy Presets
    const presets = {
        'munger-strict': {
            min_munger: 2.0, min_sales5y: 10, min_roic: 15, max_pe: 35, max_de: 2.5,
            conjunctive: true, value_trap: true, gating200w: false
        },
        'deep-value': {
            min_munger: 1.5, min_sales5y: 5, min_roic: 12, max_pe: 22, max_de: 1.5,
            conjunctive: true, value_trap: true, gating200w: false
        },
        'growth-compounder': {
            min_munger: 3.0, min_sales5y: 18, min_roic: 25, max_pe: 45, max_de: 3.0,
            conjunctive: true, value_trap: true, gating200w: false
        },
        'relaxed-screen': {
            min_munger: 1.0, min_sales5y: 0, min_roic: 10, max_pe: 55, max_de: 4.5,
            conjunctive: false, value_trap: true, gating200w: false
        }
    };

    document.querySelectorAll('.btn-preset').forEach(btn => {
        btn.addEventListener('click', () => {
            document.querySelectorAll('.btn-preset').forEach(b => b.classList.remove('active'));
            btn.classList.add('active');
            const pKey = btn.getAttribute('data-preset');
            const p = presets[pKey];
            if (!p) return;

            document.getElementById('slider-min-munger').value = p.min_munger;
            document.getElementById('val-min-munger').textContent = `${p.min_munger.toFixed(1)}x`;

            document.getElementById('slider-min-sales5y').value = p.min_sales5y;
            document.getElementById('val-min-sales5y').textContent = `${p.min_sales5y.toFixed(1)}%`;

            document.getElementById('slider-min-roic').value = p.min_roic;
            document.getElementById('val-min-roic').textContent = `${p.min_roic.toFixed(1)}%`;

            document.getElementById('slider-max-pe').value = p.max_pe;
            document.getElementById('val-max-pe').textContent = `${p.max_pe.toFixed(1)}x`;

            document.getElementById('slider-max-de').value = p.max_de;
            document.getElementById('val-max-de').textContent = `${p.max_de.toFixed(1)}x`;

            const setChk = (id, val) => {
                const el = document.getElementById(id);
                if (el) {
                    el.checked = val;
                    const card = el.closest('.toggle-card');
                    if (card) {
                        if (val) card.classList.add('active');
                        else card.classList.remove('active');
                    }
                }
            };

            setChk('chk-conjunctive', p.conjunctive);
            setChk('chk-value-trap', p.value_trap);
            setChk('chk-gating200w', p.gating200w);

            showToast(`Applied preset: ${btn.textContent.trim().split(' ')[1]}`, "⚙️");
        });
    });

    // --------------------------------------------------------------------------
    // 5. STATUS & REFRESH APIS
    // --------------------------------------------------------------------------
    async function fetchStatus() {
        try {
            const resp = await fetch('/api/munger/status');
            if (resp.ok) {
                const data = await resp.json();
                state.status = data;
                updateStatusUI(data);
            }
        } catch (e) {
            console.warn("Could not reach /api/munger/status. Local fallback active.");
            updateStatusUI({
                is_stale: false,
                lag_hours: 0.2,
                latest_bar_date: "2026-10-14",
                session_state: "REGULAR_MARKET_OPEN",
                total_constituents: 176
            });
        }
    }

    function updateStatusUI(s) {
        const clockPill = document.getElementById('market-clock-pill');
        const clockText = document.getElementById('market-clock-text');
        const stalePill = document.getElementById('staleness-pill');
        const staleText = document.getElementById('staleness-text');

        if (clockText) {
            if (s.session_state === 'REGULAR_MARKET_OPEN') {
                clockText.textContent = "NYSE ACTIVE";
                clockPill.className = "status-pill open";
            } else if (s.session_state === 'WEEKEND_CLOSED') {
                clockText.textContent = "WEEKEND CLOSED";
                clockPill.className = "status-pill";
            } else {
                clockText.textContent = "AFTER-HOURS";
                clockPill.className = "status-pill";
            }
        }

        if (stalePill && staleText) {
            if (s.is_stale) {
                stalePill.className = "status-pill stale";
                staleText.textContent = `STALE (${s.lag_hours}h lag)`;
            } else {
                stalePill.className = "status-pill fresh";
                staleText.textContent = `DATA FRESH (${s.lag_hours}h lag)`;
            }
        }

        const dBar = document.getElementById('diag-bar-date');
        const dLag = document.getElementById('diag-lag-hours');
        const dSess = document.getElementById('diag-session-state');
        const dConst = document.getElementById('diag-constituents');

        if (dBar) dBar.textContent = s.latest_bar_date || '2026-10-14';
        if (dLag) dLag.textContent = `${s.lag_hours || 0.0} Hours`;
        if (dSess) dSess.textContent = s.session_state || 'ACTIVE';
        if (dConst) dConst.textContent = `${s.total_constituents || 176} Equities`;
    }

    // Refresh Prices
    async function triggerPriceRefresh() {
        const btn = document.getElementById('btn-refresh-prices');
        const spinner = document.getElementById('refresh-spinner');
        const txt = document.getElementById('refresh-btn-text');

        if (spinner) spinner.style.display = 'inline-block';
        if (txt) txt.textContent = 'Updating...';

        try {
            const resp = await fetch('/api/munger/refresh-prices', { method: 'POST' });
            if (resp.ok) {
                const res = await resp.json();
                showToast(`Price cache refreshed in ${res.elapsed_seconds}s! Latest: ${res.latest_bar_date}`, "⚡", 5000);
                fetchStatus();
                if (state.candidates.length > 0) triggerScan();
            } else {
                const errData = await resp.json().catch(() => ({}));
                showToast(`Server refresh error: ${errData.message || resp.statusText}`, "⚠️", 5000);
            }
        } catch (e) {
            if (window.location.protocol === 'file:') {
                showToast("Running in local file mode. Run '.\\start_server.ps1' in PowerShell to connect to the live price downloader!", "ℹ️", 6500);
            } else {
                showToast("Unable to reach backend server on port 8505. Ensure '.\\start_server.ps1' is running.", "⚠️", 5000);
            }
        } finally {
            if (spinner) spinner.style.display = 'none';
            if (txt) txt.textContent = '⚡ Refresh Prices';
        }
    }

    const btnRef1 = document.getElementById('btn-refresh-prices');
    if (btnRef1) btnRef1.addEventListener('click', triggerPriceRefresh);
    const btnRef2 = document.getElementById('btn-diag-refresh');
    if (btnRef2) btnRef2.addEventListener('click', triggerPriceRefresh);

    // --------------------------------------------------------------------------
    // 6. LIVE MUNGER SCANNER API
    // --------------------------------------------------------------------------
    function gatherScanParameters() {
        const selectedUniv = document.querySelector('input[name="universe-choice"]:checked')?.value || 'sp900';
        return {
            universe: selectedUniv,
            min_munger: parseFloat(document.getElementById('slider-min-munger').value),
            min_sales5y: parseFloat(document.getElementById('slider-min-sales5y').value),
            min_roic: parseFloat(document.getElementById('slider-min-roic').value),
            max_pe: parseFloat(document.getElementById('slider-max-pe').value),
            max_de: parseFloat(document.getElementById('slider-max-de').value),
            conjunctive: document.getElementById('chk-conjunctive').checked,
            value_trap_filter: document.getElementById('chk-value-trap').checked,
            apply_anti_crest_guard: document.getElementById('chk-value-trap').checked,
            winsorize: document.getElementById('chk-value-trap').checked,
            enforce_full_cycle: document.getElementById('chk-value-trap').checked,
            use_cyclically_adjusted_ey: document.getElementById('chk-value-trap').checked,
            gating_200w: document.getElementById('chk-gating200w').checked,
            cluster_boost: document.getElementById('chk-cluster-boost').checked,
            csuite_haircut: document.getElementById('chk-csuite-haircut').checked,
            exclude_10b5_1: document.getElementById('chk-exclude-10b5-1') ? document.getElementById('chk-exclude-10b5-1').checked : true,
            min_insider_buys: parseFloat(document.getElementById('slider-min-insider').value),
            include_insider: true
        };
    }

    async function triggerScan() {
        if (state.isScanning) return;
        state.isScanning = true;
        const scanBtn = document.getElementById('btn-rescan-now');
        if (scanBtn) scanBtn.textContent = '⏳ Scanning...';

        const params = gatherScanParameters();

        try {
            const resp = await fetch('/api/munger/scan', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify(params)
            });

            if (resp.ok) {
                const data = await resp.json();
                state.candidates = data.candidates || [];
                state.medians = data.medians || { sales5y: 12.8, roic: 18.2, pe: 27.4, nd_ebitda: 1.06, de: 55.2 };
                updateKPICards(data);
                renderScreenerTable();
                showToast(`Screened ${data.total_screened} stocks! Found ${data.strike_zone_count} in Strike Zone.`, "🎯");
            } else {
                throw new Error("Scan request failed");
            }
        } catch (e) {
            console.warn("Scan API offline, loading embedded institutional seed data...", e);
            loadSeedCandidates();
        } finally {
            state.isScanning = false;
            if (scanBtn) scanBtn.textContent = '🔄 Re-Scan';
        }
    }

    const btnScanTrigger = document.getElementById('btn-trigger-scan');
    if (btnScanTrigger) btnScanTrigger.addEventListener('click', triggerScan);
    const btnRescan = document.getElementById('btn-rescan-now');
    if (btnRescan) btnRescan.addEventListener('click', triggerScan);

    function updateKPICards(data) {
        const cands = state.candidates || [];
        const total = data.total_screened || cands.length || 176;
        const strike = cands.filter(c => c.is_strike_zone).length || data.strike_zone_count || 0;
        const traps = cands.filter(c => c.is_trap).length || data.cyclical_traps_count || 0;
        const clusters = cands.filter(c => c.insider_mult > 1.0).length || data.cluster_buys_count || 0;
        const insiderConviction = cands.filter(c => c.insider_mult > 1.0 || (c.insider_buys_usd > 0 && c.insider_mult >= 1.0)).length;
        const allPassed = cands.filter(c => c.all_med).length;
        const nearMiss = cands.filter(c => c.is_near_miss || (c.passed_count === 3 && !c.is_trap)).length;
        const watchlist = total - strike - traps;

        document.getElementById('kpi-total-screened').textContent = total;
        document.getElementById('kpi-strike-zone').textContent = strike;
        document.getElementById('kpi-cyclical-traps').textContent = traps;
        document.getElementById('kpi-insider-flagged').textContent = insiderConviction || (data.cluster_buys_count || 0) + (data.csuite_haircuts_count || 0);

        if (document.getElementById('cnt-all')) document.getElementById('cnt-all').textContent = total;
        if (document.getElementById('cnt-strike')) document.getElementById('cnt-strike').textContent = strike;
        if (document.getElementById('cnt-all-passed')) document.getElementById('cnt-all-passed').textContent = allPassed;
        if (document.getElementById('cnt-nearmiss')) document.getElementById('cnt-nearmiss').textContent = nearMiss;
        if (document.getElementById('cnt-insider')) document.getElementById('cnt-insider').textContent = insiderConviction;
        if (document.getElementById('cnt-traps')) document.getElementById('cnt-traps').textContent = traps;
        if (document.getElementById('cnt-cluster')) document.getElementById('cnt-cluster').textContent = clusters;
        if (document.getElementById('cnt-watch')) document.getElementById('cnt-watch').textContent = watchlist;
    }

    // --------------------------------------------------------------------------
    // 7. SCREENER TABLE RENDERING & 4-PILLAR COLOR CODING
    // --------------------------------------------------------------------------
    function renderScreenerTable() {
        const tbody = document.getElementById('screener-table-body');
        if (!tbody) return;

        const sMinGrowth = parseFloat(document.getElementById('slider-min-sales5y')?.value || 0);
        const sMinRoic = parseFloat(document.getElementById('slider-min-roic')?.value || 0);
        const sMaxPe = parseFloat(document.getElementById('slider-max-pe')?.value || 80);
        const sMaxDe = parseFloat(document.getElementById('slider-max-de')?.value || 500);

        let filtered = state.candidates.filter(c => {
            // Filter chips
            if (state.activeFilter === 'strike' && !c.is_strike_zone) return false;
            if (state.activeFilter === 'all-passed' && !c.all_med) return false;
            if (state.activeFilter === 'nearmiss' && !(c.is_near_miss || (c.passed_count === 3 && !c.is_trap))) return false;
            if (state.activeFilter === 'insider' && !(c.insider_mult > 1.0 || (c.insider_buys_usd > 0 && c.insider_mult >= 1.0))) return false;
            if (state.activeFilter === 'traps' && !c.is_trap) return false;
            if (state.activeFilter === 'cluster' && c.insider_mult <= 1.0) return false;
            if (state.activeFilter === 'watchlist' && (c.is_strike_zone || c.is_trap)) return false;

            // Dedicated Insider Conviction toggle button
            if (state.insiderFilterActive && !(c.insider_mult > 1.0 || (c.insider_buys_usd > 0 && c.insider_mult >= 1.0))) return false;

            // Search box
            if (state.searchQuery) {
                const q = state.searchQuery.toLowerCase();
                const mTicker = c.ticker.toLowerCase().includes(q);
                const mName = (c.name || '').toLowerCase().includes(q);
                const mSector = (c.sector || '').toLowerCase().includes(q);
                if (!mTicker && !mName && !mSector) return false;
            }

            return true;
        });

        // Sorting
        filtered.sort((a, b) => {
            let valA = a[state.sortColumn];
            let valB = b[state.sortColumn];
            if (typeof valA === 'string') {
                return state.sortAsc ? valA.localeCompare(valB) : valB.localeCompare(valA);
            }
            return state.sortAsc ? (valA - valB) : (valB - valA);
        });

        if (filtered.length === 0) {
            tbody.innerHTML = `
                <tr>
                    <td colspan="15" style="text-align: center; padding: 2.5rem; color: var(--text-muted);">
                        No candidates match the active filter or search query.
                    </td>
                </tr>
            `;
            return;
        }

        const medG = (state.medians && state.medians.sales5y !== undefined) ? state.medians.sales5y : 12.8;
        const medR = (state.medians && state.medians.roic !== undefined) ? state.medians.roic : 18.2;
        const medPe = (state.medians && state.medians.pe !== undefined) ? state.medians.pe : 27.4;
        const medNd = (state.medians && state.medians.nd_ebitda !== undefined) ? state.medians.nd_ebitda : 1.06;

        tbody.innerHTML = '';
        filtered.forEach(c => {
            const tr = document.createElement('tr');
            const isSelected = state.selectedBuys.has(c.ticker);
            if (isSelected) tr.classList.add('selected');

            // 4-Pillar Qualifications against Universe Medians & Sliders:
            const passGrowth = c.pillar_pass ? c.pillar_pass.growth : (c.sales5y >= medG && c.sales5y >= sMinGrowth);
            const passRoic = c.pillar_pass ? c.pillar_pass.roic : (c.roic >= medR && c.roic >= sMinRoic);
            const passPe = c.pillar_pass ? c.pillar_pass.pe : (c.pe > 0 && c.pe <= medPe && c.pe <= sMaxPe);
            const passDe = c.pillar_pass ? c.pillar_pass.de : ((c.nd_ebitda !== undefined ? c.nd_ebitda <= medNd : c.de <= 55.2) && (c.nd_ebitda !== undefined ? c.nd_ebitda <= sMaxDe : c.de <= sMaxDe));

            const passedCount = (passGrowth ? 1 : 0) + (passRoic ? 1 : 0) + (passPe ? 1 : 0) + (passDe ? 1 : 0);
            const passAll = Boolean(c.all_med !== undefined ? c.all_med : passedCount === 4);

            let all4Badge = '';
            if (passAll) {
                all4Badge = `<span class="badge badge-pass-all" title="Passed all 4 factor hurdles simultaneously!">✅ 4/4 PASS</span>`;
            } else if (passedCount === 3) {
                const missed = !passGrowth ? 'Growth' : (!passRoic ? 'ROIC' : (!passPe ? 'P/E' : 'Solvency'));
                all4Badge = `<span class="badge badge-pass-partial" title="Passed 3 of 4 pillars (Missed: ${escapeHtml(missed)})">⚠️ 3/4 (${escapeHtml(missed)})</span>`;
            } else {
                all4Badge = `<span class="badge badge-pass-fail" title="Passed ${passedCount} of 4 factor hurdles">❌ ${passedCount}/4</span>`;
            }

            let badgeHtml = '';
            if (c.is_strike_zone) {
                if (c.insider_mult > 1.0) {
                    badgeHtml = `<span class="badge badge-strike">⭐ STRIKE ZONE (${c.insider_mult.toFixed(2)}x)</span>`;
                } else if (c.insider_mult < 1.0) {
                    badgeHtml = `<span class="badge badge-haircut">⚠️ STRIKE (HAIRCUT ${c.insider_mult.toFixed(2)}x)</span>`;
                } else {
                    badgeHtml = `<span class="badge badge-strike">⭐ STRIKE ZONE</span>`;
                }
            } else if (c.is_trap) {
                badgeHtml = `<span class="badge badge-trap">🛡️ TRAP BLOCKED</span>`;
            } else {
                badgeHtml = `<span class="badge badge-watchlist">Watchlist</span>`;
            }

            let insiderBadge = '<span style="color: var(--text-muted); font-size: 0.8rem;">1.00x</span>';
            if (c.insider_mult > 1.0) {
                const freshTag = c.fresh_buy_window === 'FRESH_5D' ? ' 🔥5D' : '';
                insiderBadge = `<span class="badge badge-boost">+15% (${c.insider_mult.toFixed(2)}x)${freshTag}</span>`;
            } else if (c.insider_mult < 1.0) {
                insiderBadge = `<span class="badge badge-haircut">-30% (${c.insider_mult.toFixed(2)}x)</span>`;
            }
            const safeTicker = escapeHtml(c.ticker);
            const safeName = escapeHtml(c.name || c.ticker);
            const tag13d = (c.activist_13d && c.activist_13d.length > 0)
                ? ` <span class="badge badge-boost" title="Schedule 13D Activist Filing (${escapeHtml(c.activist_13d[0].filer || 'Activist')})">13D</span>`
                : '';

            tr.innerHTML = `
                <td style="text-align: center;">
                    <input type="checkbox" class="candidate-select" data-ticker="${safeTicker}" ${isSelected ? 'checked' : ''}>
                </td>
                <td><strong class="mono" style="color: #60a5fa;">${safeTicker}</strong>${tag13d}</td>
                <td style="max-width: 160px; overflow: hidden; text-overflow: ellipsis;" title="${safeName}">${safeName}</td>
                <td style="text-align: right;" class="mono">$${c.spot.toFixed(2)}</td>

                <!-- Pillar 1: Growth -->
                <td style="text-align: right;" class="mono ${passGrowth ? 'cell-pillar-pass' : 'cell-pillar-fail'}" title="${passGrowth ? `Pillar 1 Pass: ≥ ${medG}% median` : `Pillar 1 Fail: < ${medG}% median`}">
                    ${c.sales5y.toFixed(1)}%
                </td>

                <!-- Pillar 2: ROIC -->
                <td style="text-align: right;" class="mono ${passRoic ? 'cell-pillar-pass' : 'cell-pillar-fail'}" title="${passRoic ? `Pillar 2 Pass: ≥ ${medR}% median` : `Pillar 2 Fail: < ${medR}% median`}">
                    ${c.roic.toFixed(1)}%
                </td>

                <!-- Pillar 3: P/E -->
                <td style="text-align: right;" class="mono ${passPe ? 'cell-pillar-pass' : 'cell-pillar-fail'}" title="${passPe ? `Pillar 3 Pass: ≤ ${medPe}x median` : `Pillar 3 Fail: > ${medPe}x median`}">
                    ${c.pe.toFixed(1)}x
                </td>

                <!-- Pillar 4: Net Debt / EBITDA -->
                <td style="text-align: right;" class="mono ${passDe ? 'cell-pillar-pass' : 'cell-pillar-fail'}" title="${passDe ? `Pillar 4 Pass: Net Debt/EBITDA ≤ ${sMaxDe}x (Median: ${medNd}x)` : `Pillar 4 Fail: Net Debt/EBITDA > ${sMaxDe}x or > ${medNd}x median`}">
                    ${c.nd_ebitda !== undefined ? (c.nd_ebitda <= 0 ? '<span style="color:#34d399;">NET CASH</span>' : `${c.nd_ebitda.toFixed(1)}x`) : `${c.de.toFixed(1)}%`}
                </td>

                <!-- All 4 Pillars Gate -->
                <td style="text-align: center;">${all4Badge}</td>

                <td style="text-align: right; color: var(--text-muted);" class="mono">${c.raw_m.toFixed(2)}</td>
                <td style="text-align: right; font-weight: 600; color: ${c.clean_m >= 2.0 ? '#38bdf8' : 'inherit'};" class="mono">${c.clean_m.toFixed(2)}</td>
                <td style="text-align: center;">${insiderBadge}</td>
                <td style="text-align: right; font-weight: 700; color: ${c.conviction_m >= 2.0 ? '#34d399' : 'inherit'}; font-size: 0.95rem;" class="mono">${c.conviction_m.toFixed(2)}</td>
                <td style="text-align: center;">${badgeHtml}</td>
                <td style="text-align: center;">
                    <button class="btn-action btn-secondary btn-inspect" data-ticker="${safeTicker}" style="padding: 4px 8px; font-size: 0.75rem;">
                        Inspect
                    </button>
                </td>
            `;

            tbody.appendChild(tr);
        });

        // Attach selection listeners
        tbody.querySelectorAll('.candidate-select').forEach(box => {
            box.addEventListener('change', (e) => {
                const sym = e.target.getAttribute('data-ticker');
                if (e.target.checked) {
                    state.selectedBuys.add(sym);
                } else {
                    state.selectedBuys.delete(sym);
                }
                renderScreenerTable();
            });
        });

        // Attach Inspect listeners
        tbody.querySelectorAll('.btn-inspect').forEach(btn => {
            btn.addEventListener('click', () => {
                const sym = btn.getAttribute('data-ticker');
                const candidate = state.candidates.find(c => c.ticker === sym);
                if (candidate) openStockModal(candidate);
            });
        });
    }

    // Dedicated Insider Conviction Toggle Button
    const btnToggleInsider = document.getElementById('btn-toggle-insider-filter');
    if (btnToggleInsider) {
        btnToggleInsider.addEventListener('click', () => {
            state.insiderFilterActive = !state.insiderFilterActive;
            if (state.insiderFilterActive) {
                btnToggleInsider.classList.remove('btn-secondary');
                btnToggleInsider.classList.add('btn-emerald');
                btnToggleInsider.textContent = '🕵️ Insider Filter: ON';
                showToast("Filtered matrix to high insider conviction candidates!", "🕵️");
            } else {
                btnToggleInsider.classList.remove('btn-emerald');
                btnToggleInsider.classList.add('btn-secondary');
                btnToggleInsider.textContent = '🕵️ Insider Filter: OFF';
                showToast("Showing all candidates across insider profiles.", "ℹ️");
            }
            renderScreenerTable();
        });
    }

    // Filter chip clicks
    document.querySelectorAll('.filter-chip').forEach(chip => {
        chip.addEventListener('click', () => {
            document.querySelectorAll('.filter-chip').forEach(c => c.classList.remove('active'));
            chip.classList.add('active');
            state.activeFilter = chip.getAttribute('data-filter');
            renderScreenerTable();
        });
    });

    // Search input
    const searchInput = document.getElementById('screener-search');
    if (searchInput) {
        searchInput.addEventListener('input', (e) => {
            state.searchQuery = e.target.value;
            renderScreenerTable();
        });
    }

    // Table header sort
    document.querySelectorAll('#screener-table th[data-sort]').forEach(th => {
        th.addEventListener('click', () => {
            const col = th.getAttribute('data-sort');
            if (state.sortColumn === col) {
                state.sortAsc = !state.sortAsc;
            } else {
                state.sortColumn = col;
                state.sortAsc = false;
            }
            renderScreenerTable();
        });
    });

    // Select all strike zone
    const btnSelectAll = document.getElementById('btn-select-all-strike');
    if (btnSelectAll) {
        btnSelectAll.addEventListener('click', () => {
            state.candidates.forEach(c => {
                if (c.is_strike_zone) state.selectedBuys.add(c.ticker);
            });
            renderScreenerTable();
            showToast(`Selected all ${state.selectedBuys.size} Strike Zone stocks for target orders!`, "☑️");
        });
    }

    // --------------------------------------------------------------------------
    // 8. STOCK MOAT DEEP DIVE MODAL & RADAR CHART
    // --------------------------------------------------------------------------
    function openStockModal(c) {
        const modal = document.getElementById('stock-modal');
        if (!modal) return;

        document.getElementById('modal-stock-title').textContent = `${c.name || c.ticker} (${c.ticker})`;
        document.getElementById('modal-stock-subtitle').textContent = `${c.sector || 'Sector'} • ${c.theme || 'Quality'} • Spot: $${c.spot.toFixed(2)}`;

        document.getElementById('modal-sales5y').textContent = `${c.sales5y.toFixed(1)}%`;
        document.getElementById('modal-roic').textContent = `${c.roic.toFixed(1)}%`;
        document.getElementById('modal-valuation').textContent = `${c.pe.toFixed(1)}x / ${c.pb.toFixed(2)}x`;
        if (c.nd_ebitda !== undefined) {
            const ndStr = c.nd_ebitda <= 0 ? "Net Cash (Fortress)" : `${c.nd_ebitda.toFixed(2)}x`;
            document.getElementById('modal-solvency').textContent = `${ndStr} (D/E: ${c.de.toFixed(1)}%)`;
        } else {
            document.getElementById('modal-solvency').textContent = `${c.de.toFixed(1)}%`;
        }

        const gatingEl = document.getElementById('modal-gating-tier');
        if (gatingEl) {
            const d100 = Number(c.dist_100w_pct || 0);
            const d200 = Number(c.dist_200w_pct || 0);
            gatingEl.textContent = `${c.gating_tier || 'HOLD_CASH'} (${d100 >= 0 ? '+' : ''}${d100.toFixed(1)}% 100W / ${d200 >= 0 ? '+' : ''}${d200.toFixed(1)}% 200W)`;
        }
        const ivrEl = document.getElementById('modal-ivr');
        if (ivrEl) {
            const ivrTxt = (c.ivr_1y !== null && c.ivr_1y !== undefined) ? `${Number(c.ivr_1y).toFixed(1)}%` : '--';
            const ivTxt = (c.iv_proxy_pct !== null && c.iv_proxy_pct !== undefined) ? `${Number(c.iv_proxy_pct).toFixed(1)}%` : '--';
            ivrEl.textContent = `1Y IVR: ${ivrTxt} | IV Proxy: ${ivTxt}`;
        }

        const badge = document.getElementById('modal-insider-badge');
        if (c.insider_mult > 1.0) {
            badge.className = "badge badge-boost";
            badge.textContent = `CLUSTER BUY (+15% / ${c.insider_mult.toFixed(2)}x)`;
        } else if (c.insider_mult < 1.0) {
            badge.className = "badge badge-haircut";
            badge.textContent = `C-SUITE HAIRCUT (-30% / ${c.insider_mult.toFixed(2)}x)`;
        } else {
            badge.className = "badge badge-watchlist";
            badge.textContent = `NEUTRAL (${c.insider_mult.toFixed(2)}x)`;
        }

        document.getElementById('modal-insider-notes').textContent = c.insider_notes || "Balanced open-market insider activity.";
        document.getElementById('modal-insider-buys').textContent = `$${Math.round(c.insider_buys_usd || 0).toLocaleString()}`;
        document.getElementById('modal-insider-sales').textContent = `$${Math.round(c.insider_sales_usd || 0).toLocaleString()}`;
        const el10b5 = document.getElementById('modal-insider-10b5');
        if (el10b5) {
            const plannedUsd = Number(c.planned_10b5_csuite_sales_usd || 0);
            el10b5.textContent = plannedUsd > 0 ? `Excluded 10b5-1 C-Suite Sales: $${Math.round(plannedUsd).toLocaleString()}` : '';
        }

        document.getElementById('modal-link-edgar').href = `https://www.sec.gov/edgar/searchedgar/companysearch?companyName=${c.ticker}`;
        document.getElementById('modal-link-research').href = c.fidelity_research || `https://digital.fidelity.com/prgw/digital/research/quote/dashboard/summary?symbol=${c.ticker}`;
        document.getElementById('modal-link-trade').href = c.fidelity_deeplink || `https://digital.fidelity.com/ftgw/digital/trade-equity/index?symbol=${c.ticker}`;

        // Render Radar Chart
        renderRadarChart(c);

        modal.classList.add('active');
    }

    function renderRadarChart(c) {
        const canvas = document.getElementById('stock-radar-chart');
        if (!canvas) return;

        if (state.radarChart) {
            state.radarChart.destroy();
        }

        const radarData = c.radar || { growth: 75, roic: 85, valuation: 45, solvency: 70 };

        state.radarChart = new Chart(canvas, {
            type: 'radar',
            data: {
                labels: ['5Y Growth (g)', 'ROIC (r)', 'Earnings Yield (y)', 'Solvency (s)'],
                datasets: [
                    {
                        label: `${c.ticker} Percentile`,
                        data: [radarData.growth, radarData.roic, radarData.valuation, radarData.solvency],
                        backgroundColor: 'rgba(59, 130, 246, 0.25)',
                        borderColor: '#3b82f6',
                        borderWidth: 2,
                        pointBackgroundColor: '#60a5fa',
                    },
                    {
                        label: 'S&P 100 Median Benchmark (50th %ile)',
                        data: [50, 50, 50, 50],
                        borderColor: 'rgba(255, 255, 255, 0.2)',
                        borderWidth: 1,
                        borderDash: [4, 4],
                        pointRadius: 0,
                    }
                ]
            },
            options: {
                responsive: true,
                maintainAspectRatio: false,
                scales: {
                    r: {
                        angleLines: { color: 'rgba(255, 255, 255, 0.08)' },
                        grid: { color: 'rgba(255, 255, 255, 0.08)' },
                        pointLabels: { color: '#94a3b8', font: { size: 10, family: 'Inter' } },
                        ticks: { display: false, min: 0, max: 100 }
                    }
                },
                plugins: {
                    legend: {
                        display: false
                    }
                }
            }
        });
    }

    const btnCloseModal = document.getElementById('btn-close-modal');
    if (btnCloseModal) {
        btnCloseModal.addEventListener('click', () => {
            document.getElementById('stock-modal').classList.remove('active');
        });
    }

    // --------------------------------------------------------------------------
    // 9. FIDELITY RECONCILIATION API & TAX DEFERRAL
    // --------------------------------------------------------------------------
    async function loadFidelityReconciliation(csvText = null) {
        try {
            const opts = csvText ? {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ csv_text: csvText })
            } : { method: 'POST' };

            const resp = await fetch('/api/munger/reconcile-fidelity', opts);
            if (resp.ok) {
                const data = await resp.json();
                state.lots = data.lots || [];
                renderFidelityLots(data);
                showToast(`Reconciled ${state.lots.length} Fidelity tax lots with live prices!`, "🏦");
            }
        } catch (e) {
            console.warn("Fidelity API offline, using seed portfolio lots...", e);
            loadSeedFidelityLots();
        }
    }

    function renderFidelityLots(data) {
        const sum = data.summary || {};
        state.portfolioSummary = sum;
        const totalVal = sum.total_value ?? 0.0;
        const totalPortVal = sum.total_portfolio_value ?? totalVal;
        const totalBasis = sum.total_basis ?? 0.0;
        const totalGain = sum.total_gain ?? 0.0;
        const gainPct = sum.total_gain_pct ?? 0.0;
        const taxSavings = sum.potential_tax_savings ?? 0.0;

        if (sum.cash_balance !== undefined && sum.cash_balance > 0) {
            const cashInput = document.getElementById('order-avail-cash');
            if (cashInput) cashInput.value = Math.round(sum.cash_balance);
        }

        document.getElementById('header-net-worth').textContent = `$${Math.round(totalPortVal).toLocaleString()}`;
        document.getElementById('port-total-val').textContent = `$${totalVal.toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
        document.getElementById('port-total-basis').textContent = `$${totalBasis.toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
        document.getElementById('port-total-gain').textContent = `${totalGain >= 0 ? '+' : ''}$${totalGain.toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 })} (${gainPct >= 0 ? '+' : ''}${gainPct.toFixed(1)}%)`;
        document.getElementById('port-tax-savings').textContent = `$${taxSavings.toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;

        const tbody = document.getElementById('fidelity-lots-body');
        if (!tbody) return;

        if (state.lots.length === 0) {
            tbody.innerHTML = `
                <tr>
                    <td colspan="11" style="text-align: center; padding: 2rem; color: var(--text-muted);">
                        No lots loaded.
                    </td>
                </tr>
            `;
            return;
        }

        tbody.innerHTML = '';
        state.lots.forEach(lot => {
            const tr = document.createElement('tr');

            const safeAction = escapeHtml(lot.action);
            let actionBadge = '';
            if (lot.action.includes('STRONG HOLD') || lot.action.includes('COMPOUND')) {
                actionBadge = `<span class="badge badge-strike">⭐ ${safeAction}</span>`;
            } else if (lot.action.includes('HOLD FOR TAX DEFERRAL') || lot.action.includes('VERIFY')) {
                actionBadge = `<span class="badge badge-haircut">⏳ ${safeAction}</span>`;
            } else if (lot.action.includes('DYNAMIC MOAT EXIT') || lot.action.includes('SELL')) {
                actionBadge = `<span class="badge badge-trap">🚨 ${safeAction}</span>`;
            } else {
                actionBadge = `<span class="badge badge-watchlist">${safeAction}</span>`;
            }

            const daysLeft = lot.days_to_ltcg !== undefined ? lot.days_to_ltcg : Math.max(0, 366 - (lot.days_held || 0));
            let taxBadge = '';
            if (lot.ltcg_status === 'TAX-EXEMPT') {
                taxBadge = `<span class="badge badge-ltcg" title="Tax-Advantaged Account (IRA / Roth / 401k / 529): Zero capital-gains tax friction">🛡️ TAX-EXEMPT</span>`;
            } else if (lot.ltcg_status === 'LTCG') {
                taxBadge = `<span class="badge badge-ltcg" title="LTCG Qualified (IRC §1222(3): > 1 calendar year)">💎 LTCG (&gt;1y)</span>`;
            } else if (lot.ltcg_status === 'UNKNOWN') {
                taxBadge = `<span class="badge badge-haircut" title="Acquisition date absent from CSV — verify tax lots in Fidelity before selling">❓ VERIFY LOTS</span>`;
            } else {
                taxBadge = `<span class="badge badge-stcg" title="STCG: Ordinary income tax rate. Hold > 1 year for LTCG.">⏳ STCG (${escapeHtml(daysLeft)}d left)</span>`;
            }

            const accSub = (lot.account && lot.account !== 'Default')
                ? `<div style="font-size: 0.68rem; color: var(--text-muted); margin-top: 2px;">${escapeHtml(lot.account)}</div>`
                : '';
            const daysDisplay = lot.days_held === null || lot.days_held === undefined ? '—' : `${lot.days_held}d`;

            tr.innerHTML = `
                <td>
                    <strong class="mono" style="color: #60a5fa;">${escapeHtml(lot.symbol)}</strong>
                    ${accSub}
                </td>
                <td style="text-align: right;" class="mono">${Number(lot.shares || 0).toFixed(1)}</td>
                <td style="text-align: right;" class="mono">$${Number(lot.cost_basis || 0).toFixed(2)}</td>
                <td style="text-align: right;" class="mono">$${Number(lot.live_price || 0).toFixed(2)}</td>
                <td style="text-align: right; font-weight: 600;" class="mono">$${Number(lot.live_value || 0).toFixed(2)}</td>
                <td style="text-align: right; color: ${lot.unrealized_gain >= 0 ? '#34d399' : '#f87171'};" class="mono">
                    ${lot.unrealized_gain >= 0 ? '+' : ''}$${Number(lot.unrealized_gain || 0).toFixed(2)} (${Number(lot.unrealized_gain_pct || 0).toFixed(1)}%)
                </td>
                <td style="text-align: center;" class="mono">${escapeHtml(daysDisplay)}</td>
                <td style="text-align: center;">${taxBadge}</td>
                <td style="text-align: center;">${actionBadge}</td>
                <td style="font-size: 0.76rem; color: var(--text-secondary); max-width: 250px;">${escapeHtml(lot.rationale)}</td>
                <td style="text-align: center;">
                    <a href="${safeHref(lot.fidelity_deeplink)}" target="_blank" rel="noopener noreferrer" class="btn-action btn-secondary" style="padding: 4px 8px; font-size: 0.74rem;">
                        Trade ↗
                    </a>
                </td>
            `;

            tbody.appendChild(tr);
        });
    }

    const btnLoadSample = document.getElementById('btn-load-sample-csv');
    if (btnLoadSample) {
        btnLoadSample.addEventListener('click', () => {
            loadFidelityReconciliation();
        });
    }

    // File Drop Zone
    const dropZone = document.getElementById('csv-drop-zone');
    const fileInput = document.getElementById('file-csv-input');

    if (dropZone && fileInput) {
        dropZone.addEventListener('dragover', (e) => {
            e.preventDefault();
            dropZone.classList.add('dragover');
        });

        dropZone.addEventListener('dragleave', () => {
            dropZone.classList.remove('dragover');
        });

        dropZone.addEventListener('drop', (e) => {
            e.preventDefault();
            dropZone.classList.remove('dragover');
            if (e.dataTransfer.files.length > 0) {
                handleUploadedCSV(e.dataTransfer.files[0]);
            }
        });

        fileInput.addEventListener('change', (e) => {
            if (e.target.files.length > 0) {
                handleUploadedCSV(e.target.files[0]);
            }
        });
    }

    function handleUploadedCSV(file) {
        const reader = new FileReader();
        reader.onload = (e) => {
            const content = e.target.result;
            loadFidelityReconciliation(content);
        };
        reader.readAsText(file);
    }

    // Modal Import
    const btnOpenFid = document.getElementById('btn-open-fidelity-modal');
    const modalFid = document.getElementById('fidelity-modal');
    const btnCloseFid = document.getElementById('btn-close-fidelity-modal');
    const btnCancelFid = document.getElementById('btn-cancel-fidelity-modal');
    const btnSubmitFid = document.getElementById('btn-submit-fidelity-csv');

    if (btnOpenFid && modalFid) {
        btnOpenFid.addEventListener('click', () => modalFid.classList.add('active'));
    }
    if (btnCloseFid && modalFid) {
        btnCloseFid.addEventListener('click', () => modalFid.classList.remove('active'));
    }
    if (btnCancelFid && modalFid) {
        btnCancelFid.addEventListener('click', () => modalFid.classList.remove('active'));
    }
    const btnModalSample = document.getElementById('btn-modal-load-sample');
    if (btnModalSample && modalFid) {
        btnModalSample.addEventListener('click', () => {
            loadFidelityReconciliation();
            modalFid.classList.remove('active');
        });
    }
    if (btnSubmitFid && modalFid) {
        btnSubmitFid.addEventListener('click', () => {
            const txt = document.getElementById('fidelity-csv-textarea').value;
            if (txt.trim()) {
                loadFidelityReconciliation(txt);
                modalFid.classList.remove('active');
            } else {
                showToast("Please paste CSV text or browse a file.", "⚠️");
            }
        });
    }

    // --------------------------------------------------------------------------
    // 9B. AUTOMATIC LOCAL FILE-WATCHER DAEMON POLLER & TRIGGER
    // --------------------------------------------------------------------------
    let lastWatcherFileTime = null;

    async function pollWatcherStatus(manualTrigger = false) {
        try {
            const url = manualTrigger ? '/api/munger/watcher-trigger' : '/api/munger/watcher-status';
            const opts = manualTrigger ? { method: 'POST' } : { method: 'GET' };
            const resp = await fetch(url, opts);
            if (!resp.ok) return;

            const data = await resp.json();
            const watcherState = manualTrigger ? (data.watcher_state || {}) : data;

            // Update UI banner elements
            const watchDirsEl = document.getElementById('watcher-watch-dirs');
            const lastFileEl = document.getElementById('watcher-last-file');
            const syncStatusEl = document.getElementById('watcher-sync-status');

            if (watchDirsEl && watcherState.watch_dirs) {
                const shortDirs = watcherState.watch_dirs.map(d => d.replace(/.*Users\\[^\\]+/, '~')).join(', ');
                watchDirsEl.textContent = `📁 Watching: ${shortDirs}`;
            }

            if (lastFileEl) {
                if (watcherState.last_detected_file) {
                    lastFileEl.textContent = `📄 Ingested: ${watcherState.last_detected_file} (${watcherState.last_detected_time || 'Just now'})`;
                    lastFileEl.style.color = '#34d399';
                } else {
                    lastFileEl.textContent = `📄 Last Ingested: None yet`;
                }
            }

            if (syncStatusEl) {
                syncStatusEl.textContent = watcherState.active 
                    ? `⏱️ Polling: Active (${watcherState.status || 'OK'})`
                    : `⏱️ Polling: Background Daemon`;
            }

            // If a newly detected file has arrived with reconciliation results
            if (watcherState.last_detected_time && watcherState.last_detected_time !== lastWatcherFileTime) {
                lastWatcherFileTime = watcherState.last_detected_time;
                if (watcherState.recon_result && watcherState.recon_result.lots) {
                    state.lots = watcherState.recon_result.lots;
                    renderFidelityLots(watcherState.recon_result);
                    showToast(`⚡ Daemon ingested ${watcherState.last_detected_file}! (${state.lots.length} lots reconciled)`, "⚡", 4000);
                } else {
                    loadFidelityReconciliation();
                }
            } else if (manualTrigger) {
                if (data.reconciled) {
                    showToast(`⚡ Ingested new CSV from Downloads!`, "⚡", 3500);
                } else {
                    showToast(`Downloads scanned: no new un-ingested Fidelity CSV found.`, "ℹ️", 3000);
                }
            }
        } catch (e) {
            console.debug("Watcher poll status error (offline mode):", e);
        }
    }

    const btnTriggerWatcher = document.getElementById('btn-trigger-watcher-check');
    if (btnTriggerWatcher) {
        btnTriggerWatcher.addEventListener('click', () => {
            btnTriggerWatcher.disabled = true;
            btnTriggerWatcher.textContent = "⏳ Scanning...";
            pollWatcherStatus(true).finally(() => {
                btnTriggerWatcher.disabled = false;
                btnTriggerWatcher.textContent = "📂 Check Downloads Now";
            });
        });
    }

    // --------------------------------------------------------------------------
    // 10. ORDER GENERATION API & COPYABLE TICKETS
    // --------------------------------------------------------------------------
    async function generateOrders() {
        const container = document.getElementById('generated-orders-container');
        if (!container) return;

        // Collect buy candidates
        let buys = Array.from(state.selectedBuys);
        if (buys.length === 0) {
            // Default to top 2 Strike-Zone compounders if none explicitly selected
            state.candidates.forEach(c => {
                if (c.is_strike_zone) buys.push(c.ticker);
            });
        }
        if (buys.length === 0) {
            buys = ['GOOGL', 'FTNT'];
        }

        // Collect lots to sell (lots with Action == SELL (MOC))
        const sells = state.lots.filter(l => l.action.includes('SELL'));
        const availCash = parseFloat(document.getElementById('order-avail-cash').value) || 100000;
        const lotsValue = (state.lots && state.lots.length > 0)
            ? state.lots.reduce((acc, l) => acc + (parseFloat(l.live_value) || 0), 0)
            : 0;
        const dynPortVal = (state.portfolioSummary && state.portfolioSummary.total_portfolio_value)
            ? state.portfolioSummary.total_portfolio_value
            : (lotsValue > 0 ? (lotsValue + availCash) : Math.max(222482.63, availCash));

        const payload = {
            selected_buys: buys,
            lots_to_sell: sells,
            available_cash: availCash,
            total_portfolio_value: dynPortVal,
            max_alloc_pct: parseFloat(document.getElementById('slider-max-alloc').value) || 15.0,
            cash_buffer_pct: parseFloat(document.getElementById('slider-cash-buffer').value) || 5.0,
            overlay_8020: state.overlay8020Active,
        };

        try {
            const resp = await fetch('/api/munger/generate-orders', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify(payload)
            });

            if (resp.ok) {
                const data = await resp.json();
                renderGeneratedOrders(data.orders || [], data.orders_csv || "");
                return;
            }
        } catch (e) {
            console.warn("Order generator API offline, generating local client tickets...", e);
        }

        // Local fallback ticket generation
        generateLocalOrderTickets(buys, sells, payload);
    }

    function renderGeneratedOrders(orders, ordersCsv) {
        const container = document.getElementById('generated-orders-container');
        if (!container) return;

        if (orders.length === 0) {
            container.innerHTML = `
                <div style="text-align: center; padding: 2rem; color: var(--text-muted);">
                    No orders needed. All holdings are within target allocation boundaries.
                </div>
            `;
            return;
        }

        container.innerHTML = '';
        orders.forEach(o => {
            const card = document.createElement('div');
            card.className = 'ticket-card';
            const isBuy = String(o.action || '').startsWith('BUY');
            const unitLabel = o.is_options_spread ? 'Contracts' : 'Shares';
            const safeOrderStr = escapeHtml(o.fidelity_order_string);

            card.innerHTML = `
                <div class="ticket-header">
                    <div>
                        <span class="badge ${isBuy ? 'badge-strike' : 'badge-trap'}">${escapeHtml(o.action)}</span>
                        <strong class="mono" style="font-size: 1.05rem; margin-left: 8px; color: #f8fafc;">${escapeHtml(o.symbol)}</strong>
                        <span style="font-size: 0.8rem; color: var(--text-secondary); margin-left: 6px;">(${escapeHtml(o.shares)} ${unitLabel} @ ~$${Number(o.limit_price || 0).toFixed(2)})</span>
                    </div>
                    <span class="mono" style="font-size: 0.95rem; font-weight: 600; color: ${isBuy ? '#38bdf8' : '#f87171'};">
                        ~$${Number(o.est_value || 0).toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 })}
                    </span>
                </div>

                <div class="ticket-string">
                    <span>${safeOrderStr}</span>
                    <button class="btn-action btn-secondary btn-copy-single" data-ticket="${safeOrderStr}" style="padding: 3px 8px; font-size: 0.74rem;">
                        📋 Copy
                    </button>
                </div>

                <div style="display: flex; justify-content: space-between; align-items: center; margin-top: 6px;">
                    <span style="font-size: 0.76rem; color: var(--text-muted);">${escapeHtml(o.rationale)}</span>
                    <a href="${safeHref(o.fidelity_deeplink)}" target="_blank" rel="noopener noreferrer" class="btn-action btn-emerald" style="padding: 4px 10px; font-size: 0.78rem;">
                        Execute on Fidelity ↗
                    </a>
                </div>
            `;
            container.appendChild(card);
        });

        // Copy single ticket listeners
        container.querySelectorAll('.btn-copy-single').forEach(b => {
            b.addEventListener('click', () => {
                const str = b.getAttribute('data-ticket');
                navigator.clipboard.writeText(str);
                showToast(`Copied: ${str}`, "📋");
            });
        });

        // Store CSV for download
        window._currentOrdersCsv = ordersCsv;
    }

    function generateLocalOrderTickets(buys, sells, payload) {
        const orders = [];
        sells.forEach(s => {
            const sym = s.symbol;
            const shares = s.shares;
            const spot = s.live_price || 345.85;
            orders.push({
                symbol: sym,
                action: "SELL",
                order_type: "MOC",
                shares: shares,
                limit_price: spot,
                est_value: shares * spot,
                rationale: s.rationale || "Munger criteria decay / tax-loss harvest.",
                fidelity_order_string: `SELL ${sym} ${shares} SHARES MOC DAY`,
                fidelity_deeplink: `https://digital.fidelity.com/ftgw/digital/trade-equity/index?symbol=${sym}`
            });
        });

        buys.forEach(b => {
            const sym = String(b || '').toUpperCase().trim();
            if (!sym) return;
            const cand = state.candidates.find(c => c.ticker === sym);
            const spot = cand ? Number(cand.spot) : (sym === 'GOOGL' ? 275.0 : (sym === 'FTNT' ? 105.0 : (sym === 'NVDA' ? 155.0 : 140.0)));
            const maxAllocDollars = (payload.total_portfolio_value || 100000) * ((payload.max_alloc_pct || 15.0) / 100.0);
            const availForBuy = Math.max(0, (payload.available_cash || 0) / Math.max(1, buys.length));
            const targetDollars = Math.min(maxAllocDollars, availForBuy);
            const baseShares = Math.floor(targetDollars / Math.max(1, spot));
            if (baseShares < 1) return;

            if (state.overlay8020Active) {
                // 80% Core Stock
                const eqShares = Math.floor(baseShares * 0.80);
                if (eqShares >= 1) {
                    const eqVal = eqShares * spot;
                    orders.push({
                        symbol: sym,
                        action: "BUY",
                        order_type: "MOC",
                        shares: eqShares,
                        limit_price: spot,
                        est_value: eqVal,
                        rationale: "80% Core Physical Stock (Tax-deferred compounder).",
                        fidelity_order_string: `BUY ${sym} ${eqShares} SHARES MOC DAY`,
                        fidelity_deeplink: `https://digital.fidelity.com/ftgw/digital/trade-equity/index?symbol=${encodeURIComponent(sym)}`
                    });
                }

                // 20% Call Spread (95C / 110C) — never force contracts if budget < 1 contract
                const step = spot >= 200 ? 5.0 : (spot >= 50 ? 2.5 : 1.0);
                const k95 = Math.round((spot * 0.95) / step) * step;
                const k110 = Math.max(k95 + step, Math.round((spot * 1.10) / step) * step);
                const debit = Number((spot * 0.065).toFixed(2));
                const contractCost = debit * 100;
                const contracts = contractCost > 0 ? Math.floor((targetDollars * 0.20) / contractCost) : 0;
                if (contracts >= 1) {
                    const spreadVal = contracts * contractCost;
                    const spreadTicket = `BUY VERTICAL CALL SPREAD ${sym} x${contracts}: BUY ${k95} CALL / SELL ${k110} CALL EXP 1Y (NET DEBIT $${debit.toFixed(2)})`;
                    orders.push({
                        symbol: sym,
                        action: "BUY (CALL SPREAD)",
                        order_type: "NET DEBIT",
                        shares: contracts,
                        limit_price: debit,
                        est_value: spreadVal,
                        rationale: `20% Asymmetric Options Overlay (95C/110C Bull Spread).`,
                        fidelity_order_string: spreadTicket,
                        fidelity_deeplink: `https://digital.fidelity.com/ftgw/digital/trade-equity/index?symbol=${encodeURIComponent(sym)}`,
                        is_options_spread: true
                    });
                }
            } else {
                orders.push({
                    symbol: sym,
                    action: "BUY",
                    order_type: "MOC",
                    shares: baseShares,
                    limit_price: spot,
                    est_value: baseShares * spot,
                    rationale: "Munger Strike Zone compounder (Target 15% cap).",
                    fidelity_order_string: `BUY ${sym} ${baseShares} SHARES MOC DAY`,
                    fidelity_deeplink: `https://digital.fidelity.com/ftgw/digital/trade-equity/index?symbol=${encodeURIComponent(sym)}`
                });
            }
        });

        let csv = "Action,Symbol,Quantity,Order_Type,Time_In_Force,Limit_Price,Estimated_Value,Rationale\n";
        orders.forEach(o => {
            csv += [
                csvCell(o.action),
                csvCell(o.symbol),
                csvCell(o.shares),
                csvCell(o.order_type),
                csvCell("DAY"),
                csvCell(Number(o.limit_price || 0).toFixed(2)),
                csvCell(Number(o.est_value || 0).toFixed(2)),
                csvCell(o.rationale)
            ].join(",") + "\n";
        });

        renderGeneratedOrders(orders, csv);
    }

    // Copy All Orders Button
    const btnCopyAll = document.getElementById('btn-copy-all-orders');
    if (btnCopyAll) {
        btnCopyAll.addEventListener('click', () => {
            const cards = document.querySelectorAll('.ticket-string span');
            if (cards.length === 0) return;
            const allText = Array.from(cards).map(c => c.textContent).join('\n');
            navigator.clipboard.writeText(allText);
            showToast(`Copied ${cards.length} Fidelity order strings to clipboard!`, "📋");
        });
    }

    // Export CSV Button
    const btnExportCsv = document.getElementById('btn-export-orders-csv');
    if (btnExportCsv) {
        btnExportCsv.addEventListener('click', () => {
            const csv = window._currentOrdersCsv;
            if (!csv) {
                showToast("No orders available to export.", "⚠️");
                return;
            }
            const blob = new Blob([csv], { type: 'text/csv;charset=utf-8;' });
            const url = URL.createObjectURL(blob);
            const a = document.createElement('a');
            a.href = url;
            a.download = `fidelity_munger_orders_${new Date().toISOString().slice(0,10)}.csv`;
            a.click();
            URL.revokeObjectURL(url);
            showToast("Downloaded Fidelity Orders CSV!", "📥");
        });
    }

    // 80/20 Overlay Checkbox Listener in Stage 6
    const chkOverlay8020 = document.getElementById('chk-overlay-8020');
    const cardOverlay8020 = document.getElementById('card-overlay-8020');
    if (chkOverlay8020) {
        chkOverlay8020.addEventListener('change', () => {
            state.overlay8020Active = chkOverlay8020.checked;
            if (cardOverlay8020) {
                if (chkOverlay8020.checked) {
                    cardOverlay8020.classList.add('active');
                } else {
                    cardOverlay8020.classList.remove('active');
                }
            }
            showToast(`80/20 Options Call Overlay: ${state.overlay8020Active ? 'ENABLED' : 'DISABLED'}`, state.overlay8020Active ? '🚀' : 'ℹ️');
            generateOrders();
        });
    }

    // --------------------------------------------------------------------------
    // 11A. OPTIONS 80/20 BULL CALL SPREADS API (95C / 110C)
    // --------------------------------------------------------------------------
    async function loadOptionsSpreads() {
        try {
            const resp = await fetch('/api/munger/options-spreads');
            if (resp.ok) {
                const data = await resp.json();
                state.spreads = data.spreads || [];
                renderSpreadsTable(state.spreads);
                return;
            }
        } catch (e) {
            console.warn("Options spreads API offline, rendering local seed spreads...", e);
        }

        renderSpreadsTable([
            {
                symbol: "NVDA", spot: 214.13, dte: 365, k95: 203.4, k110: 235.5,
                net_debit: 14.14, max_loss: 1414.0, max_profit: 1796.0, max_roc_pct: 127.0,
                breakeven: 217.54, breakeven_pct: "+1.6%",
                ticket: "BUY VERTICAL CALL SPREAD NVDA x1: BUY 203.4C / SELL 235.5C EXP 1Y (NET DEBIT $14.14)",
                fidelity_deeplink: "https://digital.fidelity.com/ftgw/digital/trade-equity/index?symbol=NVDA"
            },
            {
                symbol: "AAPL", spot: 345.85, dte: 365, k95: 328.6, k110: 380.4,
                net_debit: 22.20, max_loss: 2220.0, max_profit: 2960.0, max_roc_pct: 133.3,
                breakeven: 350.80, breakeven_pct: "+1.4%",
                ticket: "BUY VERTICAL CALL SPREAD AAPL x1: BUY 328.6C / SELL 380.4C EXP 1Y (NET DEBIT $22.20)",
                fidelity_deeplink: "https://digital.fidelity.com/ftgw/digital/trade-equity/index?symbol=AAPL"
            },
            {
                symbol: "MSFT", spot: 539.11, dte: 365, k95: 512.2, k110: 593.0,
                net_debit: 34.60, max_loss: 3460.0, max_profit: 4620.0, max_roc_pct: 133.5,
                breakeven: 546.80, breakeven_pct: "+1.4%",
                ticket: "BUY VERTICAL CALL SPREAD MSFT x1: BUY 512.2C / SELL 593.0C EXP 1Y (NET DEBIT $34.60)",
                fidelity_deeplink: "https://digital.fidelity.com/ftgw/digital/trade-equity/index?symbol=MSFT"
            },
            {
                symbol: "GOOGL", spot: 278.00, dte: 365, k95: 265.0, k110: 305.0,
                net_debit: 17.80, max_loss: 1780.0, max_profit: 2220.0, max_roc_pct: 124.7,
                breakeven: 282.80, breakeven_pct: "+1.7%",
                ticket: "BUY VERTICAL CALL SPREAD GOOGL x1: BUY 265C / SELL 305C EXP 1Y (NET DEBIT $17.80)",
                fidelity_deeplink: "https://digital.fidelity.com/ftgw/digital/trade-equity/index?symbol=GOOGL"
            }
        ]);
    }

    function renderSpreadsTable(spreads) {
        const tbody = document.getElementById('spreads-table-body');
        if (!tbody) return;

        tbody.innerHTML = '';
        spreads.forEach(s => {
            const tr = document.createElement('tr');
            tr.innerHTML = `
                <td><strong class="mono" style="color: #60a5fa;">${escapeHtml(s.symbol)}</strong></td>
                <td style="text-align: right;" class="mono">$${Number(s.spot || 0).toFixed(2)}</td>
                <td style="text-align: center;" class="mono">${escapeHtml(s.dte)}d</td>
                <td style="text-align: right;" class="mono">$${Number(s.k95 || 0).toFixed(1)}</td>
                <td style="text-align: right;" class="mono">$${Number(s.k110 || 0).toFixed(1)}</td>
                <td style="text-align: right; color: #38bdf8; font-weight: 600;" class="mono">$${Number(s.net_debit || 0).toFixed(2)}</td>
                <td style="text-align: right; color: #f87171;" class="mono">$${Number(s.max_loss || 0).toLocaleString()}</td>
                <td style="text-align: right; color: #34d399;" class="mono">+$${Number(s.max_profit || 0).toLocaleString()}</td>
                <td style="text-align: center;">
                    <span class="badge badge-strike" style="font-weight: 700;">+${escapeHtml(s.max_roc_pct)}%</span>
                </td>
                <td style="text-align: center; color: #fbbf24;" class="mono">${escapeHtml(s.breakeven_pct)}</td>
                <td style="font-family: var(--font-mono); font-size: 0.74rem; color: #38bdf8;">
                    ${escapeHtml(s.ticket)}
                </td>
                <td style="text-align: center;">
                    <a href="${safeHref(s.fidelity_deeplink)}" target="_blank" rel="noopener noreferrer" class="btn-action btn-secondary" style="padding: 3px 8px; font-size: 0.74rem;">
                        Trade ↗
                    </a>
                </td>
            `;
            tbody.appendChild(tr);
        });
    }

    // Stage 7 Sub-tab switching
    const btnTabSpreads = document.getElementById('btn-tab-call-spreads');
    const btnTabCollars = document.getElementById('btn-tab-collars');
    const btnTabVrp = document.getElementById('btn-tab-vrp');
    const panelSpreads = document.getElementById('panel-options-spreads');
    const panelCollars = document.getElementById('panel-options-collars');
    const panelVrp = document.getElementById('panel-options-vrp');

    function setActiveOptionsSubtab(tab) {
        state.activeOptionsTab = tab;
        const map = [
            ['spreads', btnTabSpreads, panelSpreads],
            ['collars', btnTabCollars, panelCollars],
            ['vrp', btnTabVrp, panelVrp],
        ];
        map.forEach(([key, btn, panel]) => {
            if (btn) {
                btn.classList.toggle('btn-primary', key === tab);
                btn.classList.toggle('btn-secondary', key !== tab);
            }
            if (panel) {
                panel.style.display = key === tab ? 'block' : 'none';
            }
        });
    }

    if (btnTabSpreads && btnTabCollars && panelSpreads && panelCollars) {
        btnTabSpreads.addEventListener('click', () => {
            setActiveOptionsSubtab('spreads');
            loadOptionsSpreads();
        });

        btnTabCollars.addEventListener('click', () => {
            setActiveOptionsSubtab('collars');
            loadOptionsCollars();
        });

        if (btnTabVrp && panelVrp) {
            btnTabVrp.addEventListener('click', () => {
                setActiveOptionsSubtab('vrp');
                loadOptionsVrp();
            });
        }
    }

    async function loadOptionsVrp() {
        try {
            const resp = await fetch('/api/munger/options-vrp');
            if (resp.ok) {
                const data = await resp.json();
                renderVrpTable(data);
                return;
            }
        } catch (e) {
            console.warn("Options VRP API offline, rendering seed VRP table...", e);
        }
        renderVrpTable({
            vol_regime: { vix: 22.0, vix_ivr_1y: 55.0, vxn: 28.0, vxn_ivr_1y: 60.0, tbill_yield_pct: 4.2, condor_regime: 'OPEN (IVR >= 50)' },
            tax_note: 'Execute index spreads via Section 1256 (XSP/XND) in Taxable, or single-stock CSP/Jade Lizards in Roth IRA.',
            entries: []
        });
    }

    function renderVrpTable(data) {
        const vol = data.vol_regime || {};
        const badge = document.getElementById('vrp-vol-regime-badge');
        if (badge) {
            const vixTxt = vol.vix !== null && vol.vix !== undefined ? `VIX ${vol.vix} (IVR ${vol.vix_ivr_1y ?? '--'}%)` : 'VIX --';
            const vxnTxt = vol.vxn !== null && vol.vxn !== undefined ? `VXN ${vol.vxn} (IVR ${vol.vxn_ivr_1y ?? '--'}%)` : 'VXN --';
            badge.textContent = `${vixTxt} • ${vxnTxt} • T-Bill ${vol.tbill_yield_pct ?? 4.2}%`;
        }
        const noteEl = document.getElementById('vrp-tax-note');
        if (noteEl && data.tax_note) {
            noteEl.textContent = data.tax_note;
        }
        const tbody = document.getElementById('vrp-table-body');
        if (!tbody) return;
        const entries = data.entries || [];
        if (entries.length === 0) {
            tbody.innerHTML = `<tr><td colspan="8" style="text-align: center; padding: 2rem; color: var(--text-muted);">No VRP entries loaded (start local server for live calculations).</td></tr>`;
            return;
        }
        tbody.innerHTML = '';
        entries.forEach(e => {
            const csp = e.csp_25d || {};
            const jl = e.jade_lizard || {};
            const ic = e.iron_condor || {};
            const ivrDisp = (e.ivr_1y !== null && e.ivr_1y !== undefined) ? `${Number(e.ivr_1y).toFixed(0)}%` : '--';
            const icHtml = ic.signal === 'ACTIVE_OPEN_CONDOR'
                ? `<span class="badge badge-strike">OPEN +$${Number(ic.est_credit || 0).toFixed(2)} (${escapeHtml(ic.put_spread)} | ${escapeHtml(ic.call_spread)})</span>`
                : `<span class="badge badge-watchlist">WAIT (IVR &lt; 50)</span>`;
            const jlBadge = jl.zero_upside_risk_valid
                ? `<span class="badge badge-boost">0-UP-RISK OK</span>`
                : `<span class="badge badge-watchlist">CHECK WIDTH</span>`;
            const tr = document.createElement('tr');
            tr.innerHTML = `
                <td><strong class="mono" style="color: #60a5fa;">${escapeHtml(e.ticker)}</strong></td>
                <td style="font-size: 0.78rem;">${escapeHtml(e.role || '')}<br><span style="color: var(--text-muted);">${escapeHtml(e.gating_tier || '')}</span></td>
                <td style="text-align: right;" class="mono">$${Number(e.spot || 0).toFixed(2)}</td>
                <td style="text-align: center;" class="mono">${escapeHtml(ivrDisp)}</td>
                <td class="mono" style="font-size: 0.78rem;">$${Number(csp.short_put || 0).toFixed(1)}P +$${Number(csp.est_credit || 0).toFixed(2)}<br><span style="color: #34d399;">${Number(csp.ann_yield_incl_tbill_pct || 0).toFixed(1)}% ann</span></td>
                <td class="mono" style="font-size: 0.78rem;">${Number(jl.short_put || 0).toFixed(1)}P / ${Number(jl.short_call || 0).toFixed(1)}-${Number(jl.long_call || 0).toFixed(1)}C +$${Number(jl.est_credit || 0).toFixed(2)} ${jlBadge}</td>
                <td>${icHtml}</td>
                <td style="text-align: center;">
                    <a href="${safeHref(e.fidelity_deeplink)}" target="_blank" rel="noopener noreferrer" class="btn-action btn-secondary" style="padding: 3px 8px; font-size: 0.74rem;">Trade ↗</a>
                </td>
            `;
            tbody.appendChild(tr);
        });
    }

    // Buffett Showdown & Audit Modal Listeners
    const btnOpenBuffett = document.getElementById('btn-open-buffett-modal');
    const modalBuffett = document.getElementById('buffett-showdown-modal');
    const btnCloseBuffett = document.getElementById('btn-close-buffett-modal');
    const btnModalCloseBuffett = document.getElementById('btn-modal-close-buffett');

    if (btnOpenBuffett && modalBuffett) {
        btnOpenBuffett.addEventListener('click', () => {
            modalBuffett.classList.add('active');
        });
    }
    if (btnCloseBuffett && modalBuffett) {
        btnCloseBuffett.addEventListener('click', () => {
            modalBuffett.classList.remove('active');
        });
    }
    if (btnModalCloseBuffett && modalBuffett) {
        btnModalCloseBuffett.addEventListener('click', () => {
            modalBuffett.classList.remove('active');
        });
    }

    // --------------------------------------------------------------------------
    // 11B. OPTIONS 80/20 COLLARS API
    // --------------------------------------------------------------------------
    async function loadOptionsCollars() {
        try {
            const resp = await fetch('/api/munger/options-collars');
            if (resp.ok) {
                const data = await resp.json();
                state.collars = data.collars || [];
                renderCollarsTable(state.collars);
                return;
            }
        } catch (e) {
            console.warn("Options collars API offline, rendering local seed collars...", e);
        }

        renderCollarsTable([
            {
                symbol: "NVDA", spot: 214.13, contracts: 1, shares_protected: 100, dte: 270,
                put_strike: 192.5, put_price: 12.80, call_strike: 246.0, call_price: 13.90,
                net_type: "CREDIT", net_premium_per_share: 1.10, downside_floor_pct: "-10.1%", upside_cap_pct: "+14.9%",
                collar_ticket: "COLLAR NVDA x1: BUY 192.5 PUT / SELL 246.0 CALL EXP ~9M (CREDIT $1.10/sh)",
                fidelity_deeplink: "https://digital.fidelity.com/ftgw/digital/trade-equity/index?symbol=NVDA"
            },
            {
                symbol: "AAPL", spot: 345.85, contracts: 2, shares_protected: 200, dte: 270,
                put_strike: 311.0, put_price: 15.20, call_strike: 398.0, call_price: 16.50,
                net_type: "CREDIT", net_premium_per_share: 1.30, downside_floor_pct: "-10.0%", upside_cap_pct: "+15.0%",
                collar_ticket: "COLLAR AAPL x2: BUY 311.0 PUT / SELL 398.0 CALL EXP ~9M (CREDIT $1.30/sh)",
                fidelity_deeplink: "https://digital.fidelity.com/ftgw/digital/trade-equity/index?symbol=AAPL"
            },
            {
                symbol: "MSFT", spot: 539.11, contracts: 1, shares_protected: 100, dte: 270,
                put_strike: 485.0, put_price: 24.10, call_strike: 620.0, call_price: 23.80,
                net_type: "DEBIT", net_premium_per_share: -0.30, downside_floor_pct: "-10.0%", upside_cap_pct: "+15.0%",
                collar_ticket: "COLLAR MSFT x1: BUY 485.0 PUT / SELL 620.0 CALL EXP ~9M (DEBIT $0.30/sh)",
                fidelity_deeplink: "https://digital.fidelity.com/ftgw/digital/trade-equity/index?symbol=MSFT"
            }
        ]);
    }

    function renderCollarsTable(collars) {
        const tbody = document.getElementById('collars-table-body');
        if (!tbody) return;

        tbody.innerHTML = '';
        collars.forEach(c => {
            const tr = document.createElement('tr');
            const isCredit = c.net_type === 'CREDIT';

            tr.innerHTML = `
                <td><strong class="mono" style="color: #60a5fa;">${escapeHtml(c.symbol)}</strong></td>
                <td style="text-align: right;" class="mono">$${Number(c.spot || 0).toFixed(2)}</td>
                <td style="text-align: center;" class="mono">${escapeHtml(c.contracts)} (${escapeHtml(c.shares_protected)} sh)</td>
                <td style="text-align: center;" class="mono">${escapeHtml(c.dte)}d</td>
                <td style="text-align: right;" class="mono">$${Number(c.put_strike || 0).toFixed(1)} ($${Number(c.put_price || 0).toFixed(2)})</td>
                <td style="text-align: right;" class="mono">$${Number(c.call_strike || 0).toFixed(1)} ($${Number(c.call_price || 0).toFixed(2)})</td>
                <td style="text-align: center;">
                    <span class="badge ${isCredit ? 'badge-strike' : 'badge-watchlist'}">
                        ${isCredit ? 'CREDIT' : 'DEBIT'} $${Math.abs(Number(c.net_premium_per_share || 0)).toFixed(2)}
                    </span>
                </td>
                <td style="text-align: center; color: #34d399;" class="mono">${escapeHtml(c.downside_floor_pct)}</td>
                <td style="text-align: center; color: #60a5fa;" class="mono">${escapeHtml(c.upside_cap_pct)}</td>
                <td style="font-family: var(--font-mono); font-size: 0.75rem; color: #38bdf8;">
                    ${escapeHtml(c.collar_ticket)}
                </td>
                <td style="text-align: center;">
                    <a href="${safeHref(c.fidelity_deeplink)}" target="_blank" rel="noopener noreferrer" class="btn-action btn-secondary" style="padding: 3px 8px; font-size: 0.74rem;">
                        Trade ↗
                    </a>
                </td>
            `;

            tbody.appendChild(tr);
        });
    }

    // --------------------------------------------------------------------------
    // 12. SEED FALLBACK DATA
    // --------------------------------------------------------------------------
    function loadSeedCandidates() {
        const seed = [
            {
                ticker: "GOOGL", name: "Alphabet Inc.", sector: "Communication Services", theme: "Search & Cloud Moat",
                spot: 248.50, sales5y: 15.2, roic: 33.4, pe: 23.8, pb: 6.8, de: 11.2, nd_ebitda: -0.70,
                raw_m: 7.42, clean_m: 7.42, insider_mult: 1.15, conviction_m: 8.53,
                all_med: true, is_strike_zone: true, is_trap: false,
                insider_notes: "Cluster Buying Boost (1.15x): 2 insiders bought $480k on open market.",
                insider_buys_usd: 480000, insider_sales_usd: 0,
                radar: { growth: 72, roic: 90, valuation: 74, solvency: 96 },
                pillar_pass: { growth: true, roic: true, pe: true, de: true }
            },
            {
                ticker: "FTNT", name: "Fortinet Inc.", sector: "Technology", theme: "Cybersecurity Cash Compounder",
                spot: 186.46, sales5y: 25.6, roic: 117.4, pe: 36.8, pb: 91.27, de: 24.1, nd_ebitda: -0.85,
                raw_m: 4.33, clean_m: 10.24, insider_mult: 0.70, conviction_m: 7.17,
                all_med: false, is_strike_zone: false, is_trap: false,
                insider_notes: "C-suite open-market distribution flagged (0.70x haircut).",
                insider_buys_usd: 0, insider_sales_usd: 24500000,
                radar: { growth: 88, roic: 99, valuation: 55, solvency: 92 },
                pillar_pass: { growth: true, roic: true, pe: false, de: true }
            },
            {
                ticker: "NVDA", name: "NVIDIA Corp", sector: "Technology", theme: "Accelerated Computing",
                spot: 214.13, sales5y: 65.2, roic: 68.4, pe: 42.1, pb: 28.5, de: 18.2, nd_ebitda: -0.12,
                raw_m: 18.36, clean_m: 18.36, insider_mult: 1.00, conviction_m: 18.36,
                all_med: false, is_strike_zone: false, is_trap: false,
                insider_notes: "Neutral open-market insider profile.",
                insider_buys_usd: 0, insider_sales_usd: 550219128,
                radar: { growth: 99, roic: 95, valuation: 48, solvency: 94 },
                pillar_pass: { growth: true, roic: true, pe: false, de: true }
            },
            {
                ticker: "LLY", name: "Eli Lilly and Co.", sector: "Healthcare", theme: "Biopharma Moat",
                spot: 1208.25, sales5y: 47.7, roic: 102.3, pe: 54.2, pb: 31.11, de: 112.5, nd_ebitda: 1.45,
                raw_m: 2.98, clean_m: 10.70, insider_mult: 1.00, conviction_m: 10.70,
                all_med: false, is_strike_zone: false, is_trap: false,
                insider_notes: "Neutral open-market insider profile.",
                insider_buys_usd: 0, insider_sales_usd: 7638150,
                radar: { growth: 95, roic: 98, valuation: 40, solvency: 85 },
                pillar_pass: { growth: true, roic: true, pe: false, de: true }
            },
            {
                ticker: "AAPL", name: "Apple Inc.", sector: "Technology", theme: "Consumer Moat",
                spot: 345.85, sales5y: 16.4, roic: 148.8, pe: 39.1, pb: 46.33, de: 78.4, nd_ebitda: 0.13,
                raw_m: 4.26, clean_m: 7.16, insider_mult: 0.70, conviction_m: 5.01,
                all_med: false, is_strike_zone: false, is_trap: false,
                insider_notes: "C-suite open-market sales flagged.",
                insider_buys_usd: 0, insider_sales_usd: 48000000,
                radar: { growth: 60, roic: 100, valuation: 45, solvency: 75 },
                pillar_pass: { growth: true, roic: true, pe: false, de: false }
            },
            {
                ticker: "MU", name: "Micron Technology", sector: "Technology", theme: "Memory Cyclical",
                spot: 939.53, sales5y: 36.8, roic: 8.2, pe: 14.5, pb: 2.8, de: 32.1,
                raw_m: 5.82, clean_m: 0.00, insider_mult: 1.00, conviction_m: 0.00,
                all_med: false, is_strike_zone: false, is_trap: true,
                insider_notes: "Blocked boom-bust memory commodity cyclical.",
                insider_buys_usd: 0, insider_sales_usd: 182280000,
                radar: { growth: 80, roic: 25, valuation: 85, solvency: 80 },
                pillar_pass: { growth: true, roic: false, pe: true, de: true }
            },
            {
                ticker: "COF", name: "Capital One Financial", sector: "Financial Services", theme: "Consumer Credit",
                spot: 154.20, sales5y: 12.4, roic: 18.2, pe: 11.2, pb: 1.15, de: 88.0,
                raw_m: 11.64, clean_m: 11.64, insider_mult: 1.00, conviction_m: 11.64,
                all_med: false, is_strike_zone: false, is_trap: false,
                insider_notes: "Neutral open-market insider profile.",
                insider_buys_usd: 0, insider_sales_usd: 0,
                radar: { growth: 55, roic: 65, valuation: 92, solvency: 68 },
                pillar_pass: { growth: false, roic: false, pe: true, de: false }
            }
        ];

        state.candidates = seed;
        updateKPICards({
            total_screened: 176,
            strike_zone_count: 3,
            cyclical_traps_count: 12,
            cluster_buys_count: 0,
            csuite_haircuts_count: 2
        });
        renderScreenerTable();
    }

    function loadSeedFidelityLots() {
        const seedLots = [
            {
                lot_id: 1, symbol: "AAPL", shares: 100.0, cost_basis: 18000.0,
                live_price: 345.85, live_value: 34585.0, unrealized_gain: 16585.0,
                unrealized_gain_pct: 92.14, days_held: 486, days_to_ltcg: 0,
                ltcg_status: "LTCG", action: "SELL (MOC)",
                rationale: "Sub-hurdle score (M=5.01). Position is LTCG (486d held). Reallocate capital to Strike Zone.",
                est_tax_savings: 0.0,
                fidelity_deeplink: "https://digital.fidelity.com/ftgw/digital/trade-equity/index?symbol=AAPL"
            },
            {
                lot_id: 2, symbol: "MSFT", shares: 50.0, cost_basis: 20000.0,
                live_price: 539.11, live_value: 26955.5, unrealized_gain: 6955.5,
                unrealized_gain_pct: 34.78, days_held: 279, days_to_ltcg: 86,
                ltcg_status: "STCG", action: "HOLD FOR TAX DEFERRAL (86d to LTCG)",
                rationale: "Sub-hurdle score (M=2.03). Defer exit 86 days to avoid ordinary income tax rate on $6,955 gain.",
                est_tax_savings: 1446.74,
                fidelity_deeplink: "https://digital.fidelity.com/ftgw/digital/trade-equity/index?symbol=MSFT"
            },
            {
                lot_id: 3, symbol: "MU", shares: 150.0, cost_basis: 10500.0,
                live_price: 939.53, live_value: 140929.5, unrealized_gain: 130429.5,
                unrealized_gain_pct: 1242.19, days_held: 76, days_to_ltcg: 289,
                ltcg_status: "STCG", action: "HOLD FOR TAX DEFERRAL (289d to LTCG)",
                rationale: "Sub-hurdle score (M=0.00). Defer exit 289 days to avoid ordinary income tax rate on $130,429 gain.",
                est_tax_savings: 27129.34,
                fidelity_deeplink: "https://digital.fidelity.com/ftgw/digital/trade-equity/index?symbol=MU"
            },
            {
                lot_id: 4, symbol: "INTC", shares: 200.0, cost_basis: 6000.0,
                live_price: 21.50, live_value: 4300.0, unrealized_gain: -1700.0,
                unrealized_gain_pct: -28.33, days_held: 215, days_to_ltcg: 150,
                ltcg_status: "STCG", action: "SELL (MOC)",
                rationale: "Immediate tax-loss harvest. Sub-hurdle score (M=0.85). Realize $1,700 loss to offset gains; redeploy.",
                est_tax_savings: 0.0,
                fidelity_deeplink: "https://digital.fidelity.com/ftgw/digital/trade-equity/index?symbol=INTC"
            }
        ];

        state.lots = seedLots;
        renderFidelityLots({
            summary: {
                total_value: 206770.0,
                total_basis: 54500.0,
                total_gain: 152270.0,
                total_gain_pct: 279.39,
                potential_tax_savings: 28576.08
            },
            lots: seedLots
        });
    }

    // --------------------------------------------------------------------------
    // 13. INITIALIZATION
    // --------------------------------------------------------------------------
    fetchStatus();
    loadSeedCandidates();
    loadSeedFidelityLots();
    pollWatcherStatus();

    // Auto-trigger live scan and background watcher poller if served over http
    if (window.location.protocol.startsWith('http')) {
        triggerScan();
        setInterval(() => {
            pollWatcherStatus(false);
        }, 3500);
    }

    // Support deep-linking to specific step via URL query parameter (e.g. ?step=4)
    const urlParams = new URLSearchParams(window.location.search);
    const initialStep = urlParams.get('step');
    if (initialStep) {
        goToStep(initialStep);
    }
});
