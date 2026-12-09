import { TRANSLATIONS } from './i18n.js';
import { state } from './state.js';
import { formatSeasonEp, formatLangs, formatBytes, beautifyHoster, formatDate } from './helpers.js';
import { checkUrls, downloadUrls, deleteReleases, fetchData } from './api.js';
import { showConfirm, openIdentifyModal } from './modals.js';

// Shared modal context hook so card actions can notify an open detail modal without circular state.
export const detailModalState = {
    current: null,
};

export const resolvePosterUrl = (posterPath) => {
    if (!posterPath) return null;
    let p = posterPath;
    if (p.startsWith('static/posters/')) p = p.replace('static/posters/', 'posters/');
    if (!p.startsWith('posters/')) p = `posters/${p}`;
    if (!p.startsWith('/')) p = '/' + p;
    return p;
};

export const getGroupTitle = (group) => (
    state.language === 'fr'
        ? (group.title_fr || group.official_title || group.title)
        : (group.official_title || group.title)
);

export const collectGroupIds = (group) => {
    const ids = [];
    Object.values(group.resolutions || {}).forEach(relList => {
        relList.forEach(rel => rel.sub_releases.forEach(sub => sub.parts.forEach(p => ids.push(p.id))));
    });
    return ids;
};

export const filterSubParts = (sub, mode) => {
    const parts = sub.parts || [];
    if (mode === 'dead') return parts.filter(p => p.status === 'dead');
    if (mode === 'new' || mode === true) return sub.is_new ? parts.filter(p => p.status !== 'dead') : [];
    return parts.filter(p => p.status !== 'dead');
};

export const countSubReleases = (group, mode = 'all') => {
    if (!group.resolutions) {
        if (mode === 'dead') return 0;
        return (mode === 'new' || mode === true) ? (group.new_count || 0) : (group.all_count ?? group.count ?? 0);
    }
    let count = 0;
    Object.values(group.resolutions).forEach(relList => {
        relList.forEach(rel => {
            rel.sub_releases.forEach(sub => {
                if (filterSubParts(sub, mode).length > 0) count++;
            });
        });
    });
    return count;
};

export const flashCopySuccess = async (btn, text) => {
    await navigator.clipboard.writeText(text);
    const icon = btn.querySelector('i');
    const originalClass = icon.className;
    icon.className = 'fas fa-check';
    btn.classList.add('success');
    setTimeout(() => {
        icon.className = originalClass;
        btn.classList.remove('success');
    }, 1000);
};

export const syncGroupCheckResults = (group, data) => {
    if (!group || !group.resolutions) return;
    const nowIso = new Date().toISOString();
    Object.values(group.resolutions).forEach(relList => {
        relList.forEach(rel => {
            (rel.sub_releases || []).forEach(sub => {
                (sub.parts || []).forEach(p => {
                    const info = data[p.url];
                    if (info && (info.status === 'alive' || info.status === 'dead')) {
                        p.status = info.status;
                        p.last_checked = nowIso;
                        if (detailModalState.current) detailModalState.current.dirty = true;
                    }
                });
            });
        });
    });
};

export const applyProviderCheckResult = (pRow, checkBtn, isDead, hasError, restoreIconClass = 'fa-heartbeat') => {
    const icon = checkBtn.querySelector('i');
    if (isDead) {
        icon.className = 'fas fa-heart-broken';
        checkBtn.style.color = 'var(--accent-red)';
        pRow.style.opacity = '0.5';
        pRow.style.borderLeft = '3px solid var(--accent-red)';
        pRow.classList.add('is-dead');
    } else if (hasError) {
        icon.className = 'fas fa-exclamation-triangle';
        checkBtn.style.color = 'var(--warning)';
        setTimeout(() => { icon.className = restoreIconClass; checkBtn.style.color = ''; }, 3000);
        pRow.classList.remove('is-dead');
        pRow.style.opacity = '';
        pRow.style.borderLeft = '';
    } else {
        icon.className = 'fas fa-check';
        checkBtn.style.color = '';
        checkBtn.classList.add('success');
        setTimeout(() => { icon.className = restoreIconClass; checkBtn.classList.remove('success'); }, 2000);
        pRow.classList.remove('is-dead');
        pRow.style.opacity = '';
        pRow.style.borderLeft = '';
    }

    if (isDead || !hasError) {
        const nowFormatted = formatDate(new Date().toISOString());
        let checkedEl = pRow.querySelector('.rel-p-checked');
        if (!checkedEl) {
            checkedEl = document.createElement('span');
            checkedEl.className = 'rel-p-checked';
            checkedEl.title = 'Last checked';
            const sizeEl = pRow.querySelector('.rel-p-size');
            if (sizeEl) pRow.insertBefore(checkedEl, sizeEl);
        }
        checkedEl.textContent = nowFormatted;
    }
};

export const createReleaseCard = (rel) => {
    const card = document.createElement('div');
    card.className = `release-card ${rel.is_new ? 'is-new' : ''}`;

    const seasonEp = formatSeasonEp(rel.season, rel.episode);
    const hasDebrid = state.config.alldebrid_enabled || state.config.realdebrid_enabled || state.config.bestdebrid_enabled;

    const subReleaseBlocks = rel.sub_releases.map((sub) => {
        const providers = {};
        sub.parts.forEach(p => {
            const cleanName = beautifyHoster(p.hoster || 'Unknown');
            if (!providers[cleanName]) {
                providers[cleanName] = { name: cleanName, partsCount: 0, totalBytes: 0, urls: [], ids: [], statuses: [], lastChecked: null };
            }
            providers[cleanName].partsCount++;
            providers[cleanName].totalBytes += (p.size_bytes || 0);
            providers[cleanName].urls.push(p.url);
            providers[cleanName].ids.push(p.id);
            if (p.status) providers[cleanName].statuses.push(p.status);
            if (p.last_checked && (!providers[cleanName].lastChecked || p.last_checked > providers[cleanName].lastChecked)) {
                providers[cleanName].lastChecked = p.last_checked;
            }
        });

        const providerRows = Object.values(providers).map(p => {
            const hasDead = p.statuses.includes('dead');
            const hasError = p.statuses.includes('error');

            let rowExtraClass = '';
            let rowStyle = '';
            let checkIconClass = 'fa-heartbeat';
            let checkIconStyle = '';
            let checkTitle = 'Check links';

            if (hasDead) {
                rowExtraClass = 'is-dead';
                rowStyle = 'opacity: 0.5; border-left: 3px solid var(--accent-red);';
                checkIconClass = 'fa-heart-broken';
                checkIconStyle = 'color: var(--accent-red);';
                checkTitle = 'Dead link(s)';
            } else if (hasError) {
                rowStyle = 'border-left: 3px solid var(--warning);';
                checkIconClass = 'fa-exclamation-triangle';
                checkIconStyle = 'color: var(--warning);';
                checkTitle = 'Hoster error';
            }

            return `
            <div class="rel-provider-row ${sub.is_new ? 'is-new' : ''} ${rowExtraClass}" style="${rowStyle}" title="${sub.raw_title || sub.title || sub.filename}">
                <span class="rel-p-name">${p.name} ${hasError ? '<i class="fas fa-exclamation-circle" style="color: var(--warning); font-size: 11px; margin-left: 4px;" title="Hoster check error"></i>' : ''}</span>
                ${p.partsCount > 1 ? `<span class="rel-p-count">${p.partsCount}F</span>` : ''}
                ${p.lastChecked ? `<span class="rel-p-checked" title="Last checked">${formatDate(p.lastChecked)}</span>` : ''}
                <span class="rel-p-size">${formatBytes(p.totalBytes)}</span>
                <div class="rel-p-actions">
                    <button class="rel-p-identify" data-ids="${p.ids.join(',')}" data-title="${sub.title || sub.filename}" title="${TRANSLATIONS[state.language].modal_identify_title}">
                        <i class="fas fa-edit"></i>
                    </button>
                    <button class="rel-p-check" data-urls="${p.urls.join('\n')}" style="${checkIconStyle}" title="${checkTitle}">
                        <i class="fas ${checkIconClass}"></i>
                    </button>
                    <button class="rel-p-copy-title" data-title="${sub.raw_title || sub.title || sub.filename}" title="${TRANSLATIONS[state.language].copy_release_name || 'Copy release name'}">
                        <i class="fas fa-tag"></i>
                    </button>
                    <button class="rel-p-copy" data-urls="${p.urls.join('\n')}" title="${TRANSLATIONS[state.language].copy_links}">
                        <i class="fas fa-copy"></i>
                    </button>
                    <button class="rel-p-delete" data-ids="${p.ids.join(',')}" title="${TRANSLATIONS[state.language].btn_delete || 'Delete'}">
                        <i class="fas fa-trash"></i>
                    </button>
                    ${hasDebrid ? `
                    <button class="rel-p-download" data-urls="${p.urls.join('\n')}" title="${TRANSLATIONS[state.language].download_links}">
                        <i class="fas fa-download"></i>
                    </button>` : ''}
                </div>
            </div>`;
        }).join('');

        return `<div class="sub-release-block">${providerRows}</div>`;
    }).join('');

    card.innerHTML = `
        <div class="rel-meta-top">
            ${rel.source_url
                ? `<a href="${rel.source_url}" target="_blank" class="rel-source-link"><i class="fas fa-server"></i> ${rel.source || '...'}</a>`
                : `<span class="rel-source-label"><i class="fas fa-server"></i> ${rel.source || '...'}</span>`
            }
            ${rel.is_new ? '<i class="fas fa-star badge-star" title="New release inside"></i>' : ''}
            <i class="fas fa-chevron-down rel-expand-icon"></i>
        </div>
        <div class="rel-tags">
            ${rel.source ? `<span class="rel-tag rel-tag-source">${rel.source_url ? `<a href="${rel.source_url}" target="_blank" rel="noopener noreferrer" onclick="event.stopPropagation()">${rel.source}</a>` : rel.source}</span>` : ''}
            ${seasonEp ? `<span class="rel-tag rel-tag-se">${seasonEp}</span>` : ''}
            ${rel.language && rel.language !== 'None' ? `<span class="rel-tag rel-tag-lang">${formatLangs(rel.language)}</span>` : ''}
            ${rel.network ? `<span class="rel-tag rel-tag-network">${rel.network}</span>` : ''}
            ${rel.v_quality ? `<span class="rel-tag rel-tag-vquality">${rel.v_quality}</span>` : ''}
            ${rel.quality ? `<span class="rel-tag rel-tag-quality">${rel.quality}</span>` : ''}
            ${rel.codec ? `<span class="rel-tag rel-tag-codec">${rel.codec}</span>` : ''}
        </div>
        <div class="rel-providers">${subReleaseBlocks}</div>
    `;

    card.onclick = () => card.classList.toggle('expanded');

    card.querySelectorAll('.rel-p-identify').forEach(btn => {
        btn.onclick = (e) => {
            e.stopPropagation();
            const ids = btn.getAttribute('data-ids').split(',').map(id => parseInt(id, 10));
            openIdentifyModal(ids, btn.getAttribute('data-title'));
        };
    });

    card.querySelectorAll('.rel-p-copy-title').forEach(btn => {
        btn.onclick = async (e) => {
            e.stopPropagation();
            try { await flashCopySuccess(btn, btn.getAttribute('data-title')); }
            catch (err) { console.error('Failed to copy title!', err); }
        };
    });

    card.querySelectorAll('.rel-p-copy').forEach(btn => {
        btn.onclick = async (e) => {
            e.stopPropagation();
            try { await flashCopySuccess(btn, btn.getAttribute('data-urls')); }
            catch (err) { console.error('Failed to copy!', err); }
        };
    });

    card.querySelectorAll('.rel-p-check').forEach(btn => {
        btn.onclick = async (e) => {
            e.stopPropagation();
            const urls = btn.getAttribute('data-urls').split('\n');
            const icon = btn.querySelector('i');
            const originalClass = icon.className;
            icon.className = 'fas fa-spinner fa-spin';
            btn.disabled = true;
            try {
                const res = await checkUrls(urls);
                if (res.ok) {
                    const data = await res.json();
                    let isDead = false;
                    let hasError = false;
                    for (const url of urls) {
                        const s = data[url] ? data[url].status : 'unknown';
                        if (s === 'dead') isDead = true;
                        if (s === 'error' || s === 'unknown') hasError = true;
                    }
                    const pRow = btn.closest('.rel-provider-row');
                    applyProviderCheckResult(pRow, btn, isDead, hasError, originalClass);
                    if (detailModalState.current?.group) {
                        syncGroupCheckResults(detailModalState.current.group, data);
                        detailModalState.current.refreshTabs?.();
                    }

                    const cardElement = btn.closest('.release-card');
                    if (cardElement) {
                        const pRows = cardElement.querySelectorAll('.rel-provider-row');
                        const deadRows = cardElement.querySelectorAll('.rel-provider-row.is-dead');
                        if (pRows.length > 0 && pRows.length === deadRows.length) {
                            cardElement.style.border = '2px solid var(--accent-red)';
                            cardElement.style.opacity = '0.6';
                        } else {
                            cardElement.style.border = '';
                            cardElement.style.opacity = '';
                        }
                    }
                } else {
                    icon.className = 'fas fa-times';
                    btn.classList.add('error');
                    setTimeout(() => { icon.className = originalClass; btn.classList.remove('error'); }, 2000);
                }
            } catch (err) {
                console.error('Check error:', err);
                icon.className = 'fas fa-times';
                btn.classList.add('error');
                setTimeout(() => { icon.className = originalClass; btn.classList.remove('error'); }, 2000);
            } finally {
                btn.disabled = false;
            }
        };
    });

    card.querySelectorAll('.rel-p-download').forEach(btn => {
        btn.onclick = async (e) => {
            e.stopPropagation();
            const urls = btn.getAttribute('data-urls').split('\n');
            const icon = btn.querySelector('i');
            const originalClass = icon.className;
            icon.className = 'fas fa-spinner fa-spin';
            btn.disabled = true;
            try {
                const res = await downloadUrls(urls);
                icon.className = res.ok ? 'fas fa-check' : 'fas fa-times';
                btn.classList.add(res.ok ? 'success' : 'error');
            } catch (err) {
                console.error('Download error:', err);
                icon.className = 'fas fa-times';
                btn.classList.add('error');
            } finally {
                setTimeout(() => {
                    icon.className = originalClass;
                    btn.classList.remove('success', 'error');
                    btn.disabled = false;
                }, 2000);
            }
        };
    });

    card.querySelectorAll('.rel-p-delete').forEach(btn => {
        btn.onclick = async (e) => {
            e.stopPropagation();
            const ids = btn.getAttribute('data-ids').split(',').map(id => parseInt(id, 10));
            const title = TRANSLATIONS[state.language].btn_delete || 'Delete';
            const msg = TRANSLATIONS[state.language].confirm_delete_release || 'Are you sure?';
            if (await showConfirm(title, msg)) {
                try {
                    const res = await deleteReleases(ids);
                    if (res.ok) fetchData('releases');
                } catch (err) {
                    console.error('Failed to delete link:', err);
                }
            }
        };
    });

    return card;
};
