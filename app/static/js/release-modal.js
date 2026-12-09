import { TRANSLATIONS } from './i18n.js';
import { state } from './state.js';
import { getImdbUrl, renderRatingDots, formatDate } from './helpers.js';
import { checkUrls, deleteReleases, ignoreReleases, fetchData, updateReleaseSource } from './api.js';
import { showConfirm, openIdentifyModal } from './modals.js';
import {
    detailModalState,
    resolvePosterUrl,
    getGroupTitle,
    collectGroupIds,
    filterSubParts,
    countSubReleases,
    flashCopySuccess,
    syncGroupCheckResults,
    applyProviderCheckResult,
    createReleaseCard,
} from './release-card.js';

const RES_ORDER = { '2160p': 5, '4K': 5, '1080p': 4, '720p': 3, '576p': 2, '480p': 1, 'SD': 0, 'HD': -1 };

const renderResolutionList = (targetEl, group, mode) => {
    targetEl.innerHTML = '';
    const resolutions = group.resolutions || {};
    const sortedRes = Object.keys(resolutions).sort((a, b) => (RES_ORDER[b] || 0) - (RES_ORDER[a] || 0));

    let renderedCount = 0;

    sortedRes.forEach(res => {
        const filteredCards = [];
        resolutions[res].forEach(rel => {
            const matchingSubs = rel.sub_releases
                .map(s => ({ ...s, parts: filterSubParts(s, mode) }))
                .filter(s => s.parts.length > 0);
            if (matchingSubs.length > 0) {
                filteredCards.push({ ...rel, sub_releases: matchingSubs });
            }
        });

        if (filteredCards.length === 0) return;
        renderedCount += filteredCards.length;

        const resRow = document.createElement('div');
        resRow.className = 'quality-row';
        resRow.innerHTML = `<div class="quality-label">${res}</div>`;

        const seasonGroups = {};
        filteredCards.forEach(rel => {
            const s = rel.season || 'Other';
            if (!seasonGroups[s]) seasonGroups[s] = [];
            seasonGroups[s].push(rel);
        });

        const sortedSeasons = Object.keys(seasonGroups).sort((a, b) => {
            if (a === 'Other') return 1;
            if (b === 'Other') return -1;
            return parseInt(a, 10) - parseInt(b, 10);
        });

        const seasonsContainer = document.createElement('div');
        seasonsContainer.className = 'seasons-container';
        resRow.appendChild(seasonsContainer);

        sortedSeasons.forEach(s => {
            const seasonDiv = document.createElement('div');
            seasonDiv.className = 'season-group';

            if (group.category === 'series' && s !== 'Other') {
                const sHeader = document.createElement('div');
                sHeader.className = 'season-header';
                sHeader.textContent = `Season ${s.toString().padStart(2, '0')}`;
                seasonDiv.appendChild(sHeader);
            }

            const grid = document.createElement('div');
            grid.className = 'quality-grid';
            seasonDiv.appendChild(grid);
            seasonGroups[s].forEach(rel => {
                const card = createReleaseCard(rel);
                card.classList.add('expanded');
                grid.appendChild(card);
            });
            seasonsContainer.appendChild(seasonDiv);
        });

        targetEl.appendChild(resRow);
    });

    if (renderedCount === 0) {
        targetEl.innerHTML = `<div class="detail-empty-links">${TRANSLATIONS[state.language].no_new_links}</div>`;
    }
};

let detailModalBound = false;

const bindDetailModalClose = () => {
    if (detailModalBound) return;
    detailModalBound = true;
    const modal = document.getElementById('release-detail-modal');
    const closeBtn = document.getElementById('close-detail-modal');
    if (!modal) return;
    const close = () => {
        const shouldRefresh = detailModalState.current?.dirty;
        modal.classList.remove('active');
        detailModalState.current = null;
        if (shouldRefresh) fetchData('releases');
    };
    closeBtn?.addEventListener('click', close);
    modal.addEventListener('click', (e) => {
        if (e.target === modal) close();
    });
    document.addEventListener('keydown', (e) => {
        if (e.key === 'Escape' && modal.classList.contains('active')) close();
    });
    window.addEventListener('release-identified', (e) => {
        if (!modal.classList.contains('active') || !detailModalState.current) return;
        const detail = { ...e.detail };
        if (detail.poster_path) {
            detail.poster_path = `${detail.poster_path}?t=${Date.now()}`;
        }
        Object.assign(detailModalState.current.group, detail);
        openReleaseModal(detailModalState.current.group, detailModalState.current.currentSource);
    });
};

const createActionBtn = (title, iconHtml, onClick, extraClass = '') => {
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = `btn-action-round ${extraClass}`.trim();
    btn.title = title;
    btn.innerHTML = iconHtml;
    btn.onclick = onClick;
    return btn;
};

export const openReleaseModal = (group, currentSource = '') => {
    bindDetailModalClose();
    detailModalState.current = { group, currentSource };
    const modal = document.getElementById('release-detail-modal');
    if (!modal) return;

    const titleText = getGroupTitle(group);
    const posterUrl = resolvePosterUrl(group.poster_path);

    const heroBg = document.getElementById('detail-hero-bg');
    const posterEl = document.getElementById('detail-poster');
    if (posterUrl) {
        heroBg.style.backgroundImage = `url("${posterUrl}")`;
        posterEl.style.backgroundImage = `url("${posterUrl}")`;
        posterEl.classList.add('has-poster');
    } else {
        heroBg.style.backgroundImage = '';
        posterEl.style.backgroundImage = '';
        posterEl.classList.remove('has-poster');
    }

    const titleEl = document.getElementById('detail-title');
    titleEl.innerHTML = group.imdb_id
        ? `<a href="${getImdbUrl(group.imdb_id)}" target="_blank" class="imdb-link">${titleText} <i class="fas fa-external-link-alt" style="font-size: 0.7em; opacity: 0.6;"></i></a>`
        : titleText;

    const catEl = document.getElementById('detail-category');
    if (group.category) {
        catEl.textContent = group.category === 'movie'
            ? TRANSLATIONS[state.language].filter_movies
            : TRANSLATIONS[state.language].filter_series;
        catEl.className = `group-category cat-${group.category}`;
    } else {
        catEl.className = 'group-category hidden';
    }

    document.getElementById('detail-year').textContent = group.year ? `(${group.year})` : '';

    const ratingEl = document.getElementById('detail-rating');
    if (group.rating) {
        ratingEl.innerHTML = renderRatingDots(group.rating);
        ratingEl.classList.remove('hidden');
    } else {
        ratingEl.classList.add('hidden');
    }

    const plotEl = document.getElementById('detail-plot');
    const plot = state.language === 'fr' ? (group.plot_fr || group.plot_en) : (group.plot_en || group.plot_fr);
    plotEl.textContent = (plot && plot !== 'N/A') ? plot : '';

    document.getElementById('detail-updated').textContent =
        `${TRANSLATIONS[state.language].msg_latest_update}: ${formatDate(group.last_updated)}`;

    const actionsEl = document.getElementById('detail-hero-actions');
    actionsEl.innerHTML = '';

    actionsEl.appendChild(createActionBtn(
        TRANSLATIONS[state.language].modal_identify_title,
        '<i class="fas fa-wand-magic-sparkles"></i>',
        () => openIdentifyModal(collectGroupIds(group), group.official_title || group.title || '', group.year),
    ));

    const btnCheckAll = createActionBtn('Vérifier tous les liens', '<i class="fas fa-heartbeat"></i>', async () => {
        const icon = btnCheckAll.querySelector('i');
        const originalClass = icon.className;
        icon.className = 'fas fa-spinner fa-spin';
        btnCheckAll.disabled = true;

        const linksBody = document.getElementById('detail-links-body');
        const allUrls = [];
        Object.values(group.resolutions || {}).forEach(relList => {
            relList.forEach(rel => {
                (rel.sub_releases || []).forEach(sub => {
                    (sub.parts || []).forEach(p => {
                        if (p.url && p.status !== 'dead' && !allUrls.includes(p.url)) allUrls.push(p.url);
                    });
                });
            });
        });

        const urlMappings = [];
        linksBody.querySelectorAll('.rel-provider-row:not(.is-dead)').forEach(pRow => {
            const checkBtn = pRow.querySelector('.rel-p-check');
            if (checkBtn) {
                const urls = checkBtn.getAttribute('data-urls').split('\n');
                urls.forEach(u => { if (u && !allUrls.includes(u)) allUrls.push(u); });
                urlMappings.push({ pRow, urls, checkBtn });
            }
        });

        if (allUrls.length === 0) {
            icon.className = originalClass;
            btnCheckAll.disabled = false;
            return;
        }

        try {
            const res = await checkUrls(allUrls);
            if (res.ok) {
                const data = await res.json();
                syncGroupCheckResults(group, data);
                urlMappings.forEach(mapping => {
                    let isDead = false;
                    let hasError = false;
                    mapping.urls.forEach(url => {
                        const s = data[url] ? data[url].status : 'unknown';
                        if (s === 'dead') isDead = true;
                        if (s === 'error' || s === 'unknown') hasError = true;
                    });
                    applyProviderCheckResult(mapping.pRow, mapping.checkBtn, isDead, hasError, 'fas fa-heartbeat');
                });
                detailModalState.current?.refreshTabs?.();
            }
        } catch (err) {
            console.error(err);
        } finally {
            icon.className = originalClass;
            btnCheckAll.disabled = false;
        }
    });
    actionsEl.appendChild(btnCheckAll);

    const btnCopyMd = createActionBtn(
        TRANSLATIONS[state.language].copy_all_markdown || 'Copier le résumé Markdown',
        '<i class="fab fa-markdown"></i>',
        async () => {
            let md = `# ${titleText} ${group.year ? `(${group.year})` : ''}\n\n`;
            const resolutions = group.resolutions || {};
            Object.keys(resolutions).sort((a, b) => (RES_ORDER[b] || 0) - (RES_ORDER[a] || 0)).forEach(res => {
                md += `## ${res}\n\n`;
                resolutions[res].forEach(rel => {
                    rel.sub_releases.forEach(sub => {
                        md += `* **${sub.raw_title || sub.title || sub.filename}**\n`;
                        sub.parts.forEach(p => { md += `  * [${p.hoster || 'Link'}](${p.url})\n`; });
                    });
                });
                md += `\n`;
            });
            try { await flashCopySuccess(btnCopyMd, md.trim()); }
            catch (err) { console.error(err); }
        },
    );
    actionsEl.appendChild(btnCopyMd);

    actionsEl.appendChild(createActionBtn(
        TRANSLATIONS[state.language].btn_ignore || 'Ignorer',
        '<i class="fas fa-eye-slash"></i>',
        async () => {
            const title = TRANSLATIONS[state.language].btn_ignore || 'Ignorer';
            const msg = TRANSLATIONS[state.language].confirm_ignore_release || 'Ignorer cette release ?';
            if (await showConfirm(title, msg)) {
                const res = await ignoreReleases(collectGroupIds(group));
                if (res.ok) {
                    modal.classList.remove('active');
                    fetchData('releases');
                }
            }
        },
    ));

    actionsEl.appendChild(createActionBtn(
        TRANSLATIONS[state.language].btn_delete,
        '<i class="fas fa-trash"></i>',
        async () => {
            const title = TRANSLATIONS[state.language].btn_delete;
            const msg = TRANSLATIONS[state.language].confirm_delete_release;
            if (await showConfirm(title, msg)) {
                const res = await deleteReleases(collectGroupIds(group));
                if (res.ok) {
                    modal.classList.remove('active');
                    fetchData('releases');
                }
            }
        },
        'btn-danger',
    ));

    if (state.sources && state.sources.length > 0) {
        const srcSelect = document.createElement('select');
        srcSelect.className = 'detail-source-select';
        srcSelect.title = 'Changer la source';
        const detectedSource = currentSource || (() => {
            for (const list of Object.values(group.resolutions || {})) {
                if (list.length && list[0].source) return list[0].source;
            }
            return '';
        })();

        const optEmpty = document.createElement('option');
        optEmpty.value = '';
        optEmpty.textContent = detectedSource || 'Source...';
        srcSelect.appendChild(optEmpty);

        state.sources.forEach(src => {
            const opt = document.createElement('option');
            opt.value = src;
            opt.textContent = src;
            if (src === detectedSource) opt.selected = true;
            srcSelect.appendChild(opt);
        });

        srcSelect.onchange = async () => {
            const newSource = srcSelect.value;
            if (!newSource || newSource === detectedSource) return;
            const ids = collectGroupIds(group);
            if (!ids.length) return;
            srcSelect.disabled = true;
            try {
                const res = await updateReleaseSource(ids, newSource);
                if (res.ok) {
                    modal.classList.remove('active');
                    fetchData('releases');
                }
            } catch (err) {
                console.error('Failed to update source:', err);
            } finally {
                srcSelect.disabled = false;
            }
        };
        actionsEl.appendChild(srcSelect);
    }

    const tabNew = document.getElementById('detail-tab-new');
    const tabAll = document.getElementById('detail-tab-all');
    const tabDead = document.getElementById('detail-tab-dead');
    const linksBody = document.getElementById('detail-links-body');

    const initTabs = () => {
        const updateCounts = () => {
            const newCount = countSubReleases(group, 'new');
            const allCount = countSubReleases(group, 'all');
            const deadCount = countSubReleases(group, 'dead');
            document.getElementById('detail-new-count').textContent = newCount;
            document.getElementById('detail-all-count').textContent = allCount;
            document.getElementById('detail-dead-count').textContent = deadCount;
            return { newCount, allCount, deadCount };
        };

        const setMode = (mode) => {
            if (detailModalState.current) detailModalState.current.mode = mode;
            tabNew.classList.toggle('active', mode === 'new');
            tabAll.classList.toggle('active', mode === 'all');
            tabDead?.classList.toggle('active', mode === 'dead');
            renderResolutionList(linksBody, group, mode);
        };

        if (detailModalState.current) {
            detailModalState.current.refreshTabs = () => {
                updateCounts();
                setMode(detailModalState.current.mode || 'all');
            };
        }

        const { newCount, allCount } = updateCounts();
        tabNew.onclick = () => setMode('new');
        tabAll.onclick = () => setMode('all');
        if (tabDead) tabDead.onclick = () => setMode('dead');
        setMode(newCount > 0 ? 'new' : (allCount > 0 ? 'all' : 'dead'));
    };

    modal.classList.add('active');

    if (!group.resolutions) {
        document.getElementById('detail-new-count').textContent = group.new_count || 0;
        document.getElementById('detail-all-count').textContent = group.all_count ?? group.count ?? 0;
        document.getElementById('detail-dead-count').textContent = 0;
        linksBody.innerHTML = '<div class="detail-empty-links"><i class="fas fa-spinner fa-spin"></i></div>';

        const url = new URL('/api/releases/detail', window.location.origin);
        if (group.imdb_id && group.imdb_id !== 'N/A') {
            url.searchParams.append('imdb_id', group.imdb_id);
        } else {
            if (group.title) url.searchParams.append('title', group.title);
            if (group.year) url.searchParams.append('year', String(group.year));
            if (group.category) url.searchParams.append('category', group.category);
        }
        fetch(url)
            .then(r => r.json())
            .then(data => {
                group.resolutions = data.resolutions || {};
                initTabs();
            })
            .catch(err => {
                console.error('Failed to load release detail:', err);
                linksBody.innerHTML = `<div class="detail-empty-links">${TRANSLATIONS[state.language].msg_no_results}</div>`;
            });
    } else {
        initTabs();
    }
};
