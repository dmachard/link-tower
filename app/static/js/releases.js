import { TRANSLATIONS } from './i18n.js';
import { state } from './state.js';
import { formatDate } from './helpers.js';
import { renderPagination } from './pagination.js';
import { fetchData } from './api.js';
import { resolvePosterUrl, getGroupTitle, countSubReleases, createReleaseCard } from './release-card.js';
import { openReleaseModal } from './release-modal.js';

export { createReleaseCard, openReleaseModal };

const createPosterCard = (group, showCatBadge = true, sourceName = '') => {
    const card = document.createElement('div');
    const posterUrl = resolvePosterUrl(group.poster_path);
    const newCount = group.new_count !== undefined ? group.new_count : countSubReleases(group, true);
    const allCount = group.all_count !== undefined ? group.all_count : countSubReleases(group, false);
    const titleText = getGroupTitle(group);
    const catClass = group.category ? `cat-${group.category}` : '';

    card.className = `poster-card ${catClass} ${posterUrl ? 'has-poster' : 'no-poster'} ${newCount > 0 ? 'has-new' : ''}`;

    const catLabel = group.category === 'movie'
        ? TRANSLATIONS[state.language].filter_movies
        : (group.category === 'series' ? TRANSLATIONS[state.language].filter_series : '');
    const catIcon = group.category === 'movie' ? 'fa-film' : (group.category === 'series' ? 'fa-tv' : '');

    const addedDate = group.last_updated ? formatDate(group.last_updated) : '';
    const countBadgeHtml = newCount > 0
        ? `<span class="poster-badge-new" title="${newCount} ${TRANSLATIONS[state.language].tab_new_links || 'nouveautés'}">+${newCount}</span>`
        : (allCount > 0
            ? `<span class="poster-badge-count" title="${allCount} ${TRANSLATIONS[state.language].tab_all_links || 'liens'}">${allCount}</span>`
            : `<span class="poster-badge-dead" title="${TRANSLATIONS[state.language].tab_dead_links || 'Liens morts'}">0</span>`);

    card.innerHTML = `
        ${posterUrl ? `<img class="poster-img" src="${posterUrl}" loading="lazy" decoding="async" alt="">` : ''}
        <div class="poster-top-badges">
            ${countBadgeHtml}
            ${(showCatBadge && catLabel) ? `<span class="poster-badge-cat cat-${group.category}"><i class="fas ${catIcon}"></i> ${catLabel}</span>` : ''}
        </div>
        ${!posterUrl ? `
            <div class="poster-typo-body">
                <div class="poster-typo-title">${titleText}</div>
                <div class="poster-typo-meta">
                    <span>${group.year || ''}</span>
                    ${addedDate ? `<span class="poster-added-date">${addedDate}</span>` : ''}
                </div>
            </div>
        ` : `
            <div class="poster-overlay">
                <div class="poster-title">${titleText}</div>
                <div class="poster-sub">
                    <span>${group.year || ''}</span>
                    ${addedDate ? `<span class="poster-added-date">${addedDate}</span>` : ''}
                </div>
            </div>
        `}
    `;

    const imgEl = card.querySelector('.poster-img');
    if (imgEl && posterUrl) {
        let retries = 0;
        const delays = [800, 2000, 4000];
        imgEl.onerror = () => {
            if (retries >= delays.length) return;
            const delay = delays[retries++];
            const sep = posterUrl.includes('?') ? '&' : '?';
            setTimeout(() => {
                imgEl.src = `${posterUrl}${sep}r=${retries}`;
            }, delay);
        };
    }

    card.onclick = () => openReleaseModal(group, sourceName);
    return card;
};

const createCarousel = (items, source, category, showCatBadge = false) => {
    const wrapper = document.createElement('div');
    wrapper.className = 'carousel-wrapper';

    const track = document.createElement('div');
    track.className = 'carousel-track';
    items.forEach(group => track.appendChild(createPosterCard(group, showCatBadge, source)));

    let page = 1;
    let loading = false;
    let hasMore = items.length >= 25;

    const loadMore = async () => {
        if (loading || !hasMore || !source) return;
        loading = true;
        const loader = document.createElement('div');
        loader.className = 'carousel-loader';
        loader.innerHTML = '<i class="fas fa-spinner fa-spin"></i>';
        track.appendChild(loader);

        try {
            const url = new URL('/api/releases', window.location.origin);
            url.searchParams.append('page', String(page + 1));
            url.searchParams.append('limit', '25');
            url.searchParams.append('source', source);
            if (category) url.searchParams.append('category', category);
            if (state.releases.resolution) url.searchParams.append('resolution', state.releases.resolution);
            if (state.releases.year) url.searchParams.append('year', state.releases.year);
            if (state.releases.network) url.searchParams.append('network', state.releases.network);
            if (state.releases.local) url.searchParams.append('local', state.releases.local);
            if (state.releases.recent) url.searchParams.append('recent', 'true');
            if (state.releases.hours) url.searchParams.append('hours', state.releases.hours);

            const res = await fetch(url);
            const data = await res.json();
            loader.remove();

            const nextItems = data.items || [];
            if (nextItems.length > 0) {
                page += 1;
                nextItems.forEach(group => track.appendChild(createPosterCard(group, showCatBadge, source)));
                hasMore = page < (data.pages || 0);
            } else {
                hasMore = false;
            }
        } catch (err) {
            console.error('Carousel loadMore error:', err);
            loader.remove();
            hasMore = false;
        } finally {
            loading = false;
        }
    };

    track.addEventListener('scroll', () => {
        if (hasMore && !loading && track.scrollLeft + track.clientWidth >= track.scrollWidth - 400) {
            loadMore();
        }
    }, { passive: true });

    const btnLeft = document.createElement('button');
    btnLeft.type = 'button';
    btnLeft.className = 'carousel-arrow carousel-arrow-left';
    btnLeft.innerHTML = '<i class="fas fa-chevron-left"></i>';
    btnLeft.onclick = () => track.scrollBy({ left: -Math.max(track.clientWidth * 0.8, 300), behavior: 'smooth' });

    const btnRight = document.createElement('button');
    btnRight.type = 'button';
    btnRight.className = 'carousel-arrow carousel-arrow-right';
    btnRight.innerHTML = '<i class="fas fa-chevron-right"></i>';
    btnRight.onclick = () => {
        track.scrollBy({ left: Math.max(track.clientWidth * 0.8, 300), behavior: 'smooth' });
        if (hasMore && !loading && track.scrollLeft + track.clientWidth >= track.scrollWidth - 600) {
            loadMore();
        }
    };

    wrapper.appendChild(btnLeft);
    wrapper.appendChild(track);
    wrapper.appendChild(btnRight);
    return wrapper;
};

const renderSourceRows = (container, rows) => {
    const catOrder = { movie: 0, series: 1 };
    const sortedRows = [...rows].sort((a, b) => {
        if (a.source === b.source) return (catOrder[a.category] ?? 2) - (catOrder[b.category] ?? 2);
        return 0;
    });

    sortedRows.forEach((row) => {
        const section = document.createElement('section');
        section.className = `source-section ${row.category ? `cat-${row.category}` : ''}`;

        const catIcon = row.category === 'movie' ? 'fa-film' : (row.category === 'series' ? 'fa-tv' : 'fa-server');

        const sourceHtml = row.source_url
            ? `<a href="${row.source_url}" target="_blank" rel="noopener noreferrer" class="source-row-link">${row.source} <i class="fas fa-external-link-alt"></i></a>`
            : `<span>${row.source}</span>`;

        const itemCount = row.total_items ?? row.total ?? 0;
        const newCount = row.new_items ?? 0;
        const upCount = row.alive_links ?? 0;
        const downCount = row.dead_links ?? 0;

        const header = document.createElement('div');
        header.className = 'source-row-header';
        header.innerHTML = `
            <div class="source-row-title">
                <i class="fas ${catIcon} source-row-icon"></i>
                ${sourceHtml}
                <div class="source-row-stats">
                    <span class="source-row-stat">${itemCount} ${itemCount > 1 ? 'items' : 'item'}</span>
                    <span class="source-row-stat ${newCount > 0 ? 'stat-new' : 'stat-muted'}">${newCount} new</span>
                    <span class="source-row-stat stat-up">${upCount} up</span>
                    <span class="source-row-stat ${downCount > 0 ? 'stat-down' : 'stat-muted'}">${downCount} down</span>
                    <button type="button" class="source-row-check-btn" title="Vérifier les 50 plus anciens liens"><i class="fas fa-heartbeat"></i></button>
                </div>
            </div>
        `;
        const srcCheckBtn = header.querySelector('.source-row-check-btn');
        if (srcCheckBtn) {
            srcCheckBtn.onclick = async () => {
                const icon = srcCheckBtn.querySelector('i');
                icon.className = 'fas fa-spinner fa-spin';
                srcCheckBtn.disabled = true;
                try {
                    const res = await fetch('/api/sources/check-links', {
                        method: 'POST',
                        headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify({ source: row.source, category: row.category || null, limit: 50 }),
                    });
                    if (res.ok) {
                        const data = await res.json();
                        if (data.status === 'empty') {
                            icon.className = 'fas fa-heartbeat';
                            srcCheckBtn.disabled = false;
                            return;
                        }
                        const statusUrl = `/api/sources/check-links/status?source=${encodeURIComponent(row.source)}${row.category ? `&category=${encodeURIComponent(row.category)}` : ''}`;
                        const poll = setInterval(async () => {
                            try {
                                const sr = await fetch(statusUrl);
                                if (sr.ok) {
                                    const sd = await sr.json();
                                    if (!sd.running) {
                                        clearInterval(poll);
                                        fetchData('releases');
                                    }
                                }
                            } catch (_) {
                                clearInterval(poll);
                                icon.className = 'fas fa-heartbeat';
                                srcCheckBtn.disabled = false;
                            }
                        }, 3000);
                        return;
                    }
                } catch (err) {
                    console.error(err);
                }
                icon.className = 'fas fa-heartbeat';
                srcCheckBtn.disabled = false;
            };
        }

        section.appendChild(header);
        section.appendChild(createCarousel(row.items, row.source, row.category));
        container.appendChild(section);
    });
};

const buildEmptyStateHtml = () => `
    <div class="empty-state">
        <div class="empty-state-icon"><i class="fas fa-film"></i></div>
        <div class="empty-state-text">${TRANSLATIONS[state.language].msg_no_results}</div>
        <div class="empty-state-subtext">${TRANSLATIONS[state.language].empty_state_subtext}</div>
    </div>`;

export const renderReleases = (groups) => {
    const container = document.getElementById('releases-container');
    const paginationEl = document.getElementById('releases-pagination');
    if (!container) return;

    container.innerHTML = '';

    const isCarouselMode = !state.releases.query;
    if (isCarouselMode) {
        const rows = state.releases.rows || [];
        if (rows.length === 0) {
            container.innerHTML = buildEmptyStateHtml();
        } else {
            renderSourceRows(container, rows);
        }
        if (paginationEl) paginationEl.innerHTML = '';
        return;
    }

    if (!groups || groups.length === 0) {
        container.innerHTML = buildEmptyStateHtml();
        renderPagination('releases');
        return;
    }

    const grid = document.createElement('div');
    grid.className = 'poster-grid';
    groups.forEach(group => grid.appendChild(createPosterCard(group)));
    container.appendChild(grid);

    renderPagination('releases');
};
